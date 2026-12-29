import json
import uuid

import pytest
from botocore.exceptions import ClientError


@pytest.fixture
def network(dms, ec2):
    region = ec2.meta.region_name
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnets = [ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{n}.0/24", AvailabilityZone=f"{region}{az}")
               ["Subnet"]["SubnetId"] for n, az in enumerate("abc", 1)]
    yield vpc, subnets
    for group in dms.describe_replication_subnet_groups()["ReplicationSubnetGroups"]:
        if group["VpcId"] == vpc:
            dms.delete_replication_subnet_group(
                ReplicationSubnetGroupIdentifier=group["ReplicationSubnetGroupIdentifier"])
    for subnet in subnets:
        ec2.delete_subnet(SubnetId=subnet)
    ec2.delete_vpc(VpcId=vpc)


def _error(exc):
    return exc.value.response["Error"]["Code"], exc.value.response["Error"]["Message"]


def _describe(dms, identifier):
    return dms.describe_replication_subnet_groups(
        Filters=[{"Name": "replication-subnet-group-id", "Values": [identifier]}])["ReplicationSubnetGroups"]


def test_dms_replication_subnet_group_lifecycle(dms, network):
    vpc, subnets = network
    region = dms.meta.region_name
    gid = f"sg-{uuid.uuid4().hex[:8]}"
    arn = f"arn:aws:dms:{region}:000000000000:subgrp:{gid}"
    created = dms.create_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="example",
        SubnetIds=subnets[:2], Tags=[{"Key": "Name", "Value": "example"}])["ReplicationSubnetGroup"]
    expected = {
        "IsReadOnly": False,
        "ReplicationSubnetGroupDescription": "example",
        "ReplicationSubnetGroupIdentifier": gid,
        "SubnetGroupStatus": "Complete",
        "Subnets": [{"SubnetAvailabilityZone": {"Name": f"{region}{az}"}, "SubnetIdentifier": subnet,
                     "SubnetStatus": "Active"} for az, subnet in zip("ab", subnets)],
        "SupportedNetworkTypes": ["IPV4"],
        "VpcId": vpc,
    }
    assert {key: created[key] for key in expected} == expected
    assert _describe(dms, gid) == [created]
    assert _describe(dms, f"{gid}-missing") == []

    assert dms.list_tags_for_resource(ResourceArn=arn)["TagList"] == [{"Key": "Name", "Value": "example"}]
    dms.add_tags_to_resource(ResourceArn=arn, Tags=[{"Key": "Name", "Value": "two"}, {"Key": "Extra", "Value": "one"}])
    tags = {t["Key"]: t["Value"] for t in dms.list_tags_for_resource(ResourceArn=arn)["TagList"]}
    assert tags == {"Name": "two", "Extra": "one"}
    dms.remove_tags_from_resource(ResourceArn=arn, TagKeys=["Name"])
    assert dms.list_tags_for_resource(ResourceArn=arn)["TagList"] == [{"Key": "Extra", "Value": "one"}]

    modified = dms.modify_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="changed",
        SubnetIds=subnets[:2])["ReplicationSubnetGroup"]
    assert modified["ReplicationSubnetGroupDescription"] == "changed"
    dms.modify_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid, SubnetIds=subnets[1:])
    group = _describe(dms, gid)[0]
    assert group["ReplicationSubnetGroupDescription"] == "changed"
    assert {s["SubnetIdentifier"] for s in group["Subnets"]} == set(subnets[1:])

    dms.delete_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid)
    assert _describe(dms, gid) == []


def test_dms_replication_subnet_group_errors(dms, network):
    _, subnets = network
    gid = f"sg-{uuid.uuid4().hex[:8]}"
    arn = f"arn:aws:dms:{dms.meta.region_name}:000000000000:subgrp:{gid}"
    unknown = "subnet-0123456789abcdef0"

    def create(subnet_ids):
        return dms.create_replication_subnet_group(
            ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="example", SubnetIds=subnet_ids)

    with pytest.raises(ClientError) as exc:
        create([])
    assert _error(exc) == ("InvalidParameterValueException", "subnets is required and should not be empty.")
    with pytest.raises(ClientError) as exc:
        create([subnets[0], unknown])
    code, message = _error(exc)
    assert code == "ResourceNotFoundFault"
    assert message.startswith("Some of the subnet id(s) are invalid: [")
    assert f"]:The subnet ID '{unknown}' does not exist" in message
    assert _describe(dms, gid) == []

    missing = ("ResourceNotFoundFault", f"Replication Subnet Group '{gid}' does not exist.")
    with pytest.raises(ClientError) as exc:
        dms.modify_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid, SubnetIds=subnets[:2])
    assert _error(exc) == missing
    with pytest.raises(ClientError) as exc:
        dms.delete_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid)
    assert _error(exc) == missing
    with pytest.raises(ClientError) as exc:
        dms.list_tags_for_resource(ResourceArn=arn)
    assert _error(exc) == ("InvalidParameterValueException",
                           f"Unable to find a subnet group matching the resource name: {arn}")

    create(subnets[:2])
    with pytest.raises(ClientError) as exc:
        create(subnets[:2])
    assert _error(exc) == ("ResourceAlreadyExistsFault", f"The Replication Subnet Group '{gid}' already exists.")
    dms.delete_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid)


@pytest.fixture
def replication_instance(dms, ec2, network):
    vpc, subnets = network
    name = f"dms-{uuid.uuid4().hex[:8]}"
    group = ec2.create_security_group(GroupName=name, Description="example", VpcId=vpc)["GroupId"]
    dms.create_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=name, ReplicationSubnetGroupDescription="example", SubnetIds=subnets[:2])
    params = {
        "ReplicationInstanceIdentifier": name, "ReplicationInstanceClass": "dms.t3.medium", "AllocatedStorage": 50,
        "EngineVersion": "3.6.1", "AutoMinorVersionUpgrade": False, "MultiAZ": False, "PubliclyAccessible": False,
        "ReplicationSubnetGroupIdentifier": name, "VpcSecurityGroupIds": [group],
        "Tags": [{"Key": "Name", "Value": "example"}]}
    created = dms.create_replication_instance(**params)["ReplicationInstance"]
    yield params, created
    try:
        dms.delete_replication_instance(ReplicationInstanceArn=created["ReplicationInstanceArn"])
    except dms.exceptions.ResourceNotFoundFault:
        pass
    ec2.delete_security_group(GroupId=group)


@pytest.fixture
def endpoints(dms):
    name = f"dms-{uuid.uuid4().hex[:8]}"
    connection = {"Username": "dms_user", "ServerName": "db.example.com", "Port": 5432, "DatabaseName": "example"}
    source = dms.create_endpoint(
        EndpointIdentifier=f"{name}-SOURCE", EndpointType="source", EngineName="aurora-postgresql", SslMode="require",
        Password="secret", **connection, Tags=[{"Key": "Name", "Value": "example"}],
        PostgreSQLSettings={**connection, "Password": "secret", "SlotName": "example", "HeartbeatFrequency": 1,
                            "ServiceAccessRoleArn": "arn:aws:iam::000000000000:role/login"})["Endpoint"]
    target = dms.create_endpoint(
        EndpointIdentifier=f"{name}-target", EndpointType="target", EngineName="s3",
        S3Settings={"BucketName": "example", "ServiceAccessRoleArn": "arn:aws:iam::000000000000:role/publish",
                    "DataFormat": "parquet", "CdcMaxBatchInterval": 60})["Endpoint"]
    yield name, source, target
    for endpoint in (source, target):
        dms.delete_endpoint(EndpointArn=endpoint["EndpointArn"])


def _filter(name, value):
    return [{"Name": name, "Values": [value]}]


def _assert_tags(dms, arn, expected):
    assert dms.list_tags_for_resource(ResourceArn=arn)["TagList"] == expected
    dms.add_tags_to_resource(ResourceArn=arn, Tags=[{"Key": "Team", "Value": "one"}])
    dms.remove_tags_from_resource(ResourceArn=arn, TagKeys=["Name"])
    assert dms.list_tags_for_resource(ResourceArn=arn)["TagList"] == [{"Key": "Team", "Value": "one"}]


def test_dms_identifiers_are_lowercased(dms, network):
    _, subnets = network
    gid = f"SG-{uuid.uuid4().hex[:8]}"
    created = dms.create_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="example",
        SubnetIds=subnets[:2])["ReplicationSubnetGroup"]
    assert created["ReplicationSubnetGroupIdentifier"] == gid.lower()
    assert _describe(dms, gid) == [created]
    dms.delete_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid)
    assert _describe(dms, gid) == []


def test_dms_replication_instance_lifecycle(dms, ec2, network, replication_instance):
    vpc, _ = network
    params, created = replication_instance
    name, arn = params["ReplicationInstanceIdentifier"], created["ReplicationInstanceArn"]
    assert created["ReplicationInstanceStatus"] == "creating"
    by_id = _filter("replication-instance-id", name)
    instance = dms.describe_replication_instances(Filters=by_id)["ReplicationInstances"][0]
    echoed = ("ReplicationInstanceIdentifier", "ReplicationInstanceClass", "AllocatedStorage", "EngineVersion",
              "AutoMinorVersionUpgrade", "MultiAZ", "PubliclyAccessible")
    assert {key: instance[key] for key in echoed} == {key: params[key] for key in echoed}
    assert instance["ReplicationInstanceStatus"] == "available"
    assert instance["ReplicationSubnetGroup"]["ReplicationSubnetGroupIdentifier"] == name
    assert instance["ReplicationSubnetGroup"]["VpcId"] == vpc
    assert instance["VpcSecurityGroups"] == [
        {"Status": "active", "VpcSecurityGroupId": params["VpcSecurityGroupIds"][0]}]
    assert instance["ReplicationInstancePrivateIpAddresses"] == [instance["ReplicationInstancePrivateIpAddress"]]

    modified = dms.modify_replication_instance(
        ReplicationInstanceArn=arn, ReplicationInstanceClass="dms.t3.large", ApplyImmediately=True)
    assert modified["ReplicationInstance"]["PendingModifiedValues"] == {"ReplicationInstanceClass": "dms.t3.large"}
    instance = dms.describe_replication_instances(Filters=by_id)["ReplicationInstances"][0]
    assert instance["ReplicationInstanceClass"] == "dms.t3.large"
    assert instance["PendingModifiedValues"] == {}
    default = ec2.describe_security_groups(Filters=[
        {"Name": "vpc-id", "Values": [vpc]}, {"Name": "group-name", "Values": ["default"]}])["SecurityGroups"][0]
    dms.modify_replication_instance(ReplicationInstanceArn=arn, VpcSecurityGroupIds=[default["GroupId"]])
    instance = dms.describe_replication_instances(Filters=by_id)["ReplicationInstances"][0]
    assert [g["VpcSecurityGroupId"] for g in instance["VpcSecurityGroups"]] == [default["GroupId"]]
    _assert_tags(dms, arn, params["Tags"])

    with pytest.raises(ClientError) as exc:
        dms.create_replication_instance(**params)
    assert _error(exc) == ("ResourceAlreadyExistsFault", "The specified ReplicationInstance is already in use.")
    with pytest.raises(ClientError) as exc:
        dms.create_replication_instance(**{**params, "ReplicationInstanceIdentifier": f"{name}-other",
                                           "ReplicationSubnetGroupIdentifier": f"{name}-missing"})
    assert _error(exc) == ("InvalidParameterValueException",
                           f"Replication Subnet Group '{name}-missing' does not exist.")


def test_dms_endpoint_lifecycle(dms, endpoints):
    name, source, target = endpoints
    modified = dms.modify_endpoint(
        EndpointArn=target["EndpointArn"], EngineName="s3", S3Settings={"CdcMaxBatchInterval": 120})["Endpoint"]
    assert modified == {**target, "S3Settings": {**target["S3Settings"], "CdcMaxBatchInterval": 120}}
    assert source["EndpointIdentifier"] == f"{name}-source"
    assert (source["EndpointType"], source["Status"], source["SslMode"]) == ("SOURCE", "active", "require")
    assert source["ServiceAccessRoleArn"] == "arn:aws:iam::000000000000:role/login"
    assert "Password" not in source and "Password" not in source["PostgreSQLSettings"]
    assert (target["EndpointType"], target["SslMode"]) == ("TARGET", "none")
    assert target["ServiceAccessRoleArn"] == "arn:aws:iam::000000000000:role/publish"
    assert "KmsKeyId" in source and "KmsKeyId" not in target
    by_id = _filter("endpoint-id", f"{name}-source")
    assert dms.describe_endpoints(Filters=by_id)["Endpoints"] == [source]

    dms.modify_endpoint(EndpointArn=source["EndpointArn"], PostgreSQLSettings={"HeartbeatFrequency": 5})
    modified = dms.describe_endpoints(Filters=by_id)["Endpoints"][0]
    assert modified["PostgreSQLSettings"] == {**source["PostgreSQLSettings"], "HeartbeatFrequency": 5}
    dms.modify_endpoint(EndpointArn=source["EndpointArn"], Port=5433, Password="changed")
    modified = dms.describe_endpoints(Filters=by_id)["Endpoints"][0]
    assert "Password" not in modified and "Password" not in modified["PostgreSQLSettings"]
    assert modified["Port"] == modified["PostgreSQLSettings"]["Port"] == 5433
    _refused(dms.describe_replication_tasks, "ResourceNotFoundFault",
             "No Replication Tasks found using filtered Endpoints.",
             Filters=_filter("endpoint-arn", source["EndpointArn"]))
    _assert_tags(dms, source["EndpointArn"], [{"Key": "Name", "Value": "example"}])

    with pytest.raises(ClientError) as exc:
        dms.create_endpoint(EndpointIdentifier=f"{name}-source", EndpointType="source", EngineName="aurora-postgresql")
    assert _error(exc) == ("ResourceAlreadyExistsFault", f'ReplicationEndpoint "{name}-source" already in use.')


def _mappings(table):
    return json.dumps({"rules": [{
        "rule-type": "selection", "rule-id": "1", "rule-name": "1", "rule-action": "explicit",
        "object-locator": {"schema-name": "public", "table-name": table}}]})


@pytest.fixture
def replication_task(dms, replication_instance, endpoints):
    _, instance = replication_instance
    name, source, target = endpoints
    params = {
        "ReplicationTaskIdentifier": name, "MigrationType": "cdc", "TableMappings": _mappings("orders"),
        "ReplicationInstanceArn": instance["ReplicationInstanceArn"], "SourceEndpointArn": source["EndpointArn"],
        "TargetEndpointArn": target["EndpointArn"], "Tags": [{"Key": "Name", "Value": "example"}],
        "ReplicationTaskSettings": json.dumps({"Logging": {"EnableLogging": True}})}
    created = dms.create_replication_task(**params)["ReplicationTask"]
    yield params, created
    try:
        dms.delete_replication_task(ReplicationTaskArn=created["ReplicationTaskArn"])
    except dms.exceptions.ResourceNotFoundFault:
        pass


def test_dms_replication_task_lifecycle(dms, replication_task, endpoints):
    params, created = replication_task
    name, source, target = endpoints
    arn = created["ReplicationTaskArn"]
    assert created["Status"] == "creating"
    by_id = _filter("replication-task-id", name)
    task = dms.describe_replication_tasks(Filters=by_id)["ReplicationTasks"][0]
    assert task["Status"] == "ready"
    assert {key: task[key] for key in params if key != "Tags"} == {
        key: value for key, value in params.items() if key != "Tags"}
    for endpoint in (source, target):
        assert dms.describe_replication_tasks(
            Filters=_filter("endpoint-arn", endpoint["EndpointArn"]))["ReplicationTasks"] == [task]
    with pytest.raises(ClientError) as exc:
        dms.create_replication_task(**params)
    assert _error(exc) == ("ResourceAlreadyExistsFault", f'ReplicationTask "{name}" already in use.')

    modified = dms.modify_replication_task(
        ReplicationTaskArn=arn, MigrationType="cdc", TableMappings=_mappings("customers"))["ReplicationTask"]
    assert modified["Status"] == "modifying"
    task = dms.describe_replication_tasks(Filters=by_id)["ReplicationTasks"][0]
    assert (task["Status"], task["TableMappings"]) == ("ready", _mappings("customers"))
    assert task["ReplicationTaskSettings"] == params["ReplicationTaskSettings"]
    _assert_tags(dms, arn, params["Tags"])

    assert dms.delete_replication_task(ReplicationTaskArn=arn)["ReplicationTask"]["Status"] == "deleting"
    with pytest.raises(ClientError) as exc:
        dms.describe_replication_tasks(Filters=by_id)
    assert _error(exc) == ("ResourceNotFoundFault", "No Tasks found matching provided filters")


def _task(dms, arn):
    return dms.describe_replication_tasks(Filters=_filter("replication-task-arn", arn))["ReplicationTasks"][0]


def test_dms_change_task_start_stop_resume(dms, replication_task):
    _, created = replication_task
    arn = created["ReplicationTaskArn"]
    assert dms.describe_table_statistics(ReplicationTaskArn=arn)["TableStatistics"] == []
    _refused(dms.stop_replication_task, "InvalidResourceStateFault",
             f"Replication Task: {arn} is currently not running.", ReplicationTaskArn=arn)

    started = dms.start_replication_task(
        ReplicationTaskArn=arn, StartReplicationTaskType="start-replication",
        CdcStartPosition="0/401B338")["ReplicationTask"]
    assert (started["Status"], started["CdcStartPosition"]) == ("starting", "0/401B338")
    assert "ReplicationTaskStats" not in started
    dms.get_waiter("replication_task_running").wait(Filters=_filter("replication-task-arn", arn))
    task = _task(dms, arn)
    assert task["ReplicationTaskStats"]["TablesLoaded"] == 1
    assert "FullLoadStartDate" not in task["ReplicationTaskStats"]
    _refused(dms.start_replication_task, "InvalidResourceStateFault",
             "Task cannot be started, please wait for the task to be stopped",
             ReplicationTaskArn=arn, StartReplicationTaskType="resume-processing")

    table = dms.describe_table_statistics(ReplicationTaskArn=arn)["TableStatistics"][0]
    assert (table["TableName"], table["TableState"]) == ("orders", "Table completed")

    stopping = dms.stop_replication_task(ReplicationTaskArn=arn)["ReplicationTask"]
    assert stopping["Status"] == "stopping"
    assert "ReplicationTaskStats" not in stopping
    dms.get_waiter("replication_task_stopped").wait(Filters=_filter("replication-task-arn", arn))
    task = _task(dms, arn)
    assert task["StopReason"] == "Stop Reason NORMAL"
    stats = task["ReplicationTaskStats"]
    assert stats["StopDate"]

    resumed = dms.start_replication_task(
        ReplicationTaskArn=arn, StartReplicationTaskType="resume-processing")["ReplicationTask"]
    assert (resumed["Status"], resumed["CdcStartPosition"]) == ("starting", "0/401B338")
    task = _task(dms, arn)
    assert task["Status"] == "running"
    assert "StopReason" not in task
    for field in ("FreshStartDate", "StopDate"):
        assert task["ReplicationTaskStats"][field] == stats[field]

    dms.stop_replication_task(ReplicationTaskArn=arn)
    modified = dms.modify_replication_task(
        ReplicationTaskArn=arn, TableMappings=_mappings("customers"))["ReplicationTask"]
    assert "ReplicationTaskStats" not in modified
    deleted = dms.delete_replication_task(ReplicationTaskArn=arn)["ReplicationTask"]
    assert (deleted["Status"], deleted["StopReason"]) == ("deleting", "Stop Reason NORMAL")
    assert "ReplicationTaskStats" not in deleted


def test_dms_full_load_task_finishes(dms, replication_task):
    params, _ = replication_task
    arn = dms.create_replication_task(**{
        **params, "ReplicationTaskIdentifier": f"{params['ReplicationTaskIdentifier']}-load",
        "MigrationType": "full-load"})["ReplicationTask"]["ReplicationTaskArn"]
    try:
        dms.start_replication_task(ReplicationTaskArn=arn, StartReplicationTaskType="start-replication")
        assert _task(dms, arn)["Status"] == "running"
        task = _task(dms, arn)
        assert (task["Status"], task["StopReason"]) == ("stopped", "Stop Reason FULL_LOAD_ONLY_FINISHED")
        assert task["ReplicationTaskStats"]["FullLoadProgressPercent"] == 100
        assert task["ReplicationTaskStats"]["FullLoadStartDate"]
        table = dms.describe_table_statistics(ReplicationTaskArn=arn)["TableStatistics"][0]
        assert (table["SchemaName"], table["TableName"], table["TableState"]) == (
            "public", "orders", "Table completed")
    finally:
        dms.delete_replication_task(ReplicationTaskArn=arn)


def test_dms_describe_tasks_without_settings(dms, replication_task):
    _, created = replication_task
    task = dms.describe_replication_tasks(
        Filters=_filter("replication-task-arn", created["ReplicationTaskArn"]),
        WithoutSettings=True)["ReplicationTasks"][0]
    assert task["Status"] == "ready"
    assert not {"ReplicationTaskSettings", "TableMappings"} & set(task)


def test_dms_new_task_tests_its_connections(dms, replication_task):
    params, _ = replication_task
    connections = dms.describe_connections(
        Filters=_filter("endpoint-arn", params["SourceEndpointArn"]))["Connections"]
    assert [connection["Status"] for connection in connections] == ["successful"]


def test_dms_connections(dms, replication_instance, endpoints):
    _, instance = replication_instance
    _, source, target = endpoints
    pair = {"ReplicationInstanceArn": instance["ReplicationInstanceArn"], "EndpointArn": source["EndpointArn"]}
    filters = (_filter("replication-instance-arn", pair["ReplicationInstanceArn"])
               + _filter("endpoint-arn", pair["EndpointArn"]))
    expected = {**pair, "EndpointIdentifier": source["EndpointIdentifier"],
                "ReplicationInstanceIdentifier": instance["ReplicationInstanceIdentifier"]}
    dms.test_connection(**{**pair, "EndpointArn": target["EndpointArn"]})
    assert dms.test_connection(**pair)["Connection"] == {**expected, "Status": "testing"}
    assert dms.describe_connections(Filters=filters)["Connections"] == [{**expected, "Status": "successful"}]
    missing = source["EndpointArn"].rsplit(":", 1)[0] + ":MISSING"
    _refused(dms.test_connection, "ResourceNotFoundFault",
             f"The specified endpoint: {missing} does not exist", **{**pair, "EndpointArn": missing})
    _refused(dms.test_connection, "ResourceNotFoundFault", "Can't find replication instance.",
             **{**pair, "ReplicationInstanceArn": pair["ReplicationInstanceArn"] + "X"})
    dms.delete_replication_instance(ReplicationInstanceArn=pair["ReplicationInstanceArn"])
    assert dms.describe_connections(Filters=filters)["Connections"] == []


def _refused(operation, code, message, **params):
    with pytest.raises(ClientError) as exc:
        operation(**params)
    assert _error(exc) == (code, message)


def test_dms_subnet_group_needs_one_vpc_and_two_zones(dms, ec2, network):
    vpc, subnets = network
    region = ec2.meta.region_name
    gid = f"sg-{uuid.uuid4().hex[:8]}"
    other_vpc = ec2.create_vpc(CidrBlock="10.1.0.0/16")["Vpc"]["VpcId"]
    other = ec2.create_subnet(VpcId=other_vpc, CidrBlock="10.1.1.0/24", AvailabilityZone=f"{region}b")["Subnet"]["SubnetId"]
    dms.create_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="example", SubnetIds=subnets[:2])
    create = {"ReplicationSubnetGroupIdentifier": f"{gid}-new", "ReplicationSubnetGroupDescription": "example"}
    try:
        for operation, params in ((dms.create_replication_subnet_group, create),
                                  (dms.modify_replication_subnet_group, {"ReplicationSubnetGroupIdentifier": gid})):
            _refused(operation, "InvalidParameterValueException",
                     f"Subnet has different VPC Id: {vpc} than{other_vpc}", SubnetIds=[subnets[0], other], **params)
            with pytest.raises(ClientError) as exc:
                operation(SubnetIds=subnets[:1], **params)
            code, message = _error(exc)
            assert code == "ReplicationSubnetGroupDoesNotCoverEnoughAZs"
            assert message.endswith(f"Current AZ coverage: 1. Valid availability zones are: "
                                    f"[{region}a, {region}b, {region}c]")
    finally:
        ec2.delete_subnet(SubnetId=other)
        ec2.delete_vpc(VpcId=other_vpc)
    assert {s["SubnetIdentifier"] for s in _describe(dms, gid)[0]["Subnets"]} == set(subnets[:2])
    assert _describe(dms, f"{gid}-new") == []


def test_dms_resources_in_use_are_kept(dms, replication_instance, endpoints, replication_task):
    params, instance = replication_instance
    _, source, target = endpoints
    name = params["ReplicationInstanceIdentifier"]
    _refused(dms.delete_replication_subnet_group, "InvalidResourceStateFault",
             f"Cannot delete the subnet group '{name}' because at least one replication instance: {name} "
             "is still using it.", ReplicationSubnetGroupIdentifier=name)
    _refused(dms.delete_replication_instance, "InvalidResourceStateFault",
             f"Replication Instance '{name}' has one or more replication tasks.",
             ReplicationInstanceArn=instance["ReplicationInstanceArn"])
    for endpoint in (source, target):
        arn = endpoint["EndpointArn"]
        _refused(dms.delete_endpoint, "InvalidResourceStateFault",
                 f"Endpoint {arn} is part of one or more ReplicationTasks.", EndpointArn=arn)


def test_dms_task_references_must_exist(dms, replication_task):
    params, _ = replication_task
    params = {**params, "ReplicationTaskIdentifier": f"{params['ReplicationTaskIdentifier']}-new"}
    for field, code, message in (
        ("ReplicationInstanceArn", "InvalidParameterValueException", "Replication Instance ARN:{} does not exist"),
        ("SourceEndpointArn", "ResourceNotFoundFault", "Endpoint ARN:{} does not exist"),
        ("TargetEndpointArn", "ResourceNotFoundFault", "Endpoint ARN:{} does not exist"),
    ):
        arn = params[field][:-26] + "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        _refused(dms.create_replication_task, code, message.format(arn), **{**params, field: arn})


def test_dms_filters(dms, endpoints):
    name, source, target = endpoints
    for filters, expected in (
        (_filter("endpoint-arn", target["EndpointArn"]), [target]),
        (_filter("endpoint-id", f"{name}-source"), [source]),
    ):
        assert dms.describe_endpoints(Filters=filters)["Endpoints"] == expected
    assert source in dms.describe_endpoints()["Endpoints"]
    for operation in (dms.describe_replication_subnet_groups, dms.describe_replication_instances,
                      dms.describe_endpoints, dms.describe_replication_tasks):
        _refused(operation, "InvalidParameterValueException", "Unrecognized filter name: made-up",
                 Filters=_filter("made-up", "x"))


def test_dms_tag_calls_accept_an_arn_without_account(dms, network):
    _, subnets = network
    gid = f"sg-{uuid.uuid4().hex[:8]}"
    dms.create_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="example", SubnetIds=subnets[:2],
        Tags=[{"Key": "Name", "Value": "example"}])
    arn = f"arn:aws:dms:{dms.meta.region_name}::subgrp:{gid}"
    _assert_tags(dms, arn, [{"Key": "Name", "Value": "example"}])


def test_dms_tag_calls_check_the_arn_and_the_key(dms, endpoints):
    name, source, _ = endpoints
    arn = source["EndpointArn"]
    region = dms.meta.region_name
    for wrong in (arn.replace(":000000000000:", ":111111111111:"), arn.replace(f":{region}:", ":eu-west-3:")):
        _refused(dms.list_tags_for_resource, "InvalidParameterValueException",
                 f"Invalid value {wrong} for ResourceArn", ResourceArn=wrong)
    keyless = ("InvalidParameterValueException", "Tag’s ‘Key’ attribute value should not be null.")
    _refused(dms.add_tags_to_resource, *keyless, ResourceArn=arn, Tags=[{"Value": "one"}])
    _refused(dms.create_endpoint, *keyless, EndpointIdentifier=f"{name}-new", EndpointType="source",
             EngineName="aurora-postgresql", Tags=[{"Value": "one"}])
    _refused(dms.describe_endpoints, "ResourceNotFoundFault", "No Endpoints found matching provided filters",
             Filters=_filter("endpoint-id", f"{name}-new"))


def test_dms_missing_resources(dms):
    def arn(kind):
        return f"arn:aws:dms:{dms.meta.region_name}:000000000000:{kind}:ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    rep, endpoint, task = arn("rep"), arn("endpoint"), arn("task")
    for operation, params, message in (
        (dms.describe_replication_instances, {"Filters": _filter("replication-instance-id", "missing")},
         "No instances found matching provided filters"),
        (dms.modify_replication_instance, {"ReplicationInstanceArn": rep}, f"Replication Instance not found: {rep}"),
        (dms.delete_replication_instance, {"ReplicationInstanceArn": rep},
         f"Replication instance for {rep} not found."),
        (dms.list_tags_for_resource, {"ResourceArn": rep},
         f"Could not find a ReplicationInstance matching the resource name: {rep}"),
        (dms.describe_endpoints, {"Filters": _filter("endpoint-id", "missing")},
         "No Endpoints found matching provided filters"),
        (dms.describe_replication_tasks, {"Filters": _filter("replication-task-id", "missing")},
         "No Tasks found matching provided filters"),
        (dms.modify_endpoint, {"EndpointArn": endpoint}, "Specified endpoint does not exist."),
        (dms.delete_endpoint, {"EndpointArn": endpoint}, f"Endpoint for {endpoint} not found."),
        (dms.list_tags_for_resource, {"ResourceArn": endpoint},
         f"Could not find a ReplicationEndpoint matching the resource name: {endpoint}"),
        (dms.modify_replication_task, {"ReplicationTaskArn": task},
         f"Replication Task does not exist for Arn : {task}"),
        (dms.describe_replication_tasks, {"Filters": _filter("replication-task-arn", task)},
         "No tasks found using provided filter."),
        (dms.start_replication_task,
         {"ReplicationTaskArn": task, "StartReplicationTaskType": "start-replication"},
         f"Replication Task does not exist for Arn : {task}"),
        (dms.stop_replication_task, {"ReplicationTaskArn": task}, f"Replication Task ARN:{task} does not exist"),
        (dms.describe_table_statistics, {"ReplicationTaskArn": task}, f"Replication task (ARN) '{task}' not found"),
        (dms.delete_replication_task, {"ReplicationTaskArn": task}, f"Replication Task for {task} not found."),
        (dms.list_tags_for_resource, {"ResourceArn": task},
         f"Could not find a ReplicationTask matching the resource name: {task}"),
    ):
        with pytest.raises(ClientError) as exc:
            operation(**params)
        assert _error(exc) == ("ResourceNotFoundFault", message)
