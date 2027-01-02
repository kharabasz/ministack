"""
AWS Database Migration Service, control plane only (#2969).

Create, describe, modify and delete for replication subnet groups, replication instances,
endpoints and replication tasks, start and stop for tasks, connection tests, table statistics,
and ListTagsForResource, AddTagsToResource and RemoveTagsFromResource on their ARNs. A started
task changes state, but no data is replicated.
Shapes follow us-east-2 captures (2026-12-11, 2026-12-22 and 2026-12-29).
"""

import copy
import json
import logging
import random
import string
import time
import uuid

from ministack.core.arn import ArnParseError, parse_arn
from ministack.core.responses import (
    AccountRegionScopedDict,
    error_response_json,
    get_account_id,
    get_region,
    json_response,
)

logger = logging.getLogger("dms")

_CONTENT_TYPE = "application/x-amz-json-1.1"

_subnet_groups = AccountRegionScopedDict()
_instances = AccountRegionScopedDict()
_endpoints = AccountRegionScopedDict()
_tasks = AccountRegionScopedDict()
_connections = AccountRegionScopedDict()
_tags = AccountRegionScopedDict()

_STATE = {
    "subnet_groups": _subnet_groups,
    "instances": _instances,
    "endpoints": _endpoints,
    "tasks": _tasks,
    "connections": _connections,
    "tags": _tags,
}

_TAGGED_TYPES = {
    "rep": "ReplicationInstance",
    "endpoint": "ReplicationEndpoint",
    "task": "ReplicationTask",
}

_TABLE_STATISTICS = {
    **dict.fromkeys((
        "AppliedDdls", "AppliedDeletes", "AppliedInserts", "AppliedUpdates", "Ddls", "Deletes",
        "FullLoadCondtnlChkFailedRows", "FullLoadErrorRows", "FullLoadRows", "Inserts",
        "ResyncProgress", "ResyncRowsAttempted", "ResyncRowsFailed", "ResyncRowsSucceeded",
        "Updates", "ValidationFailedRecords", "ValidationPendingRecords",
        "ValidationSuspendedRecords"), 0),
    "FullLoadReloaded": False,
    "ResyncState": "Not enabled",
    "TableState": "Table completed",
    "ValidationState": "Not enabled",
}

_CONNECTION_FIELDS = ("DatabaseName", "Port", "ServerName", "Username")

_ENGINE_DISPLAY_NAMES = {
    "aurora-postgresql": "Amazon Aurora PostgreSQL",
    "s3": "Amazon S3",
}


def reset():
    for store in _STATE.values():
        store.clear()


def get_state():
    return copy.deepcopy(_STATE)


def load_persisted_state(data):
    for name, store in _STATE.items():
        store.update(data.get(name, {}))


def _json(body):
    return json_response(body, content_type=_CONTENT_TYPE)


def _error(code, message):
    return error_response_json(code, message, 400, content_type=_CONTENT_TYPE)


def _new_arn(kind):
    resource_id = "".join(random.choices(string.ascii_uppercase + "234567", k=26))
    return f"arn:aws:dms:{get_region()}:{get_account_id()}:{kind}:{resource_id}"


def _tag_key(arn):
    return arn.split(":", 5)[-1]


def _tag_error(data):
    if any(tag.get("Key") is None for tag in data.get("Tags") or []):
        return _error("InvalidParameterValueException", "Tag’s ‘Key’ attribute value should not be null.")
    return None


def _fields(data, *skipped):
    return {key: value for key, value in data.items() if key != "Tags" and key not in skipped}


def _has_identifier(store, field, identifier):
    return any(item[field] == identifier for item in store.values())


def _filtered(store, data, fields):
    items = list(store.values())
    for f in data.get("Filters") or []:
        if f.get("Name") not in fields:
            return [], _error("InvalidParameterValueException", f"Unrecognized filter name: {f.get('Name')}")
        values = {value.lower() for value in f.get("Values") or []}
        items = [item for item in items
                 if values & {item[field].lower() for field in fields[f["Name"]]}]
    return items, None


def _not_found(identifier):
    return _error("ResourceNotFoundFault", f"Replication Subnet Group '{identifier}' does not exist.")


def _resolve_subnets(subnet_ids):
    from ministack.services import ec2

    if not subnet_ids:
        return None, None, _error("InvalidParameterValueException", "subnets is required and should not be empty.")
    ec2._ensure_defaults_initialized()
    for subnet_id in subnet_ids:
        if subnet_id not in ec2._subnets:
            return None, None, _error(
                "ResourceNotFoundFault",
                f"Some of the subnet id(s) are invalid: [{', '.join(subnet_ids)}]:"
                f"The subnet ID '{subnet_id}' does not exist")
    subnets = [ec2._subnets[subnet_id] for subnet_id in subnet_ids]
    vpc_id = subnets[0]["VpcId"]
    for subnet in subnets:
        if subnet["VpcId"] != vpc_id:
            return None, None, _error("InvalidParameterValueException",
                                      f"Subnet has different VPC Id: {vpc_id} than{subnet['VpcId']}")
    if len({subnet["AvailabilityZone"] for subnet in subnets}) < 2:
        zones = ", ".join(f"{get_region()}{letter}" for letter in "abc")
        return None, None, _error(
            "ReplicationSubnetGroupDoesNotCoverEnoughAZs",
            "Replication Subnet Group doesn't meet availability zone coverage requirement. Please create a subnet "
            "group containing subnets to cover at least 2 availability zones using the DMS console or CLI commands "
            "create-replication-subnet-group or modify-replication-subnet-group. Current AZ coverage: 1. "
            f"Valid availability zones are: [{zones}]")
    return [{
        "SubnetAvailabilityZone": {"Name": subnet["AvailabilityZone"]},
        "SubnetIdentifier": subnet["SubnetId"],
        "SubnetStatus": "Active",
    } for subnet in subnets], vpc_id, None


def _create_replication_subnet_group(data):
    identifier = data.get("ReplicationSubnetGroupIdentifier", "").lower()
    if identifier in _subnet_groups:
        return _error("ResourceAlreadyExistsFault",
                      f"The Replication Subnet Group '{identifier}' already exists.")
    subnets, vpc_id, err = _resolve_subnets(data.get("SubnetIds") or [])
    err = err or _tag_error(data)
    if err:
        return err
    _subnet_groups[identifier] = {
        "IsReadOnly": False,
        "ReplicationSubnetGroupArn": f"arn:aws:dms:{get_region()}:{get_account_id()}:subgrp:{identifier}",
        "ReplicationSubnetGroupDescription": data.get("ReplicationSubnetGroupDescription", ""),
        "ReplicationSubnetGroupIdentifier": identifier,
        "SubnetGroupStatus": "Complete",
        "Subnets": subnets,
        "SupportedNetworkTypes": ["IPV4"],
        "VpcId": vpc_id,
    }
    _tags[f"subgrp:{identifier}"] = list(data.get("Tags") or [])
    return _json({"ReplicationSubnetGroup": _subnet_groups[identifier]})


def _describe_replication_subnet_groups(data):
    groups, err = _filtered(_subnet_groups, data, {
        "replication-subnet-group-id": ["ReplicationSubnetGroupIdentifier"]})
    return err or _json({"ReplicationSubnetGroups": groups})


def _modify_replication_subnet_group(data):
    identifier = data.get("ReplicationSubnetGroupIdentifier", "").lower()
    group = _subnet_groups.get(identifier)
    if group is None:
        return _not_found(identifier)
    subnets, vpc_id, err = _resolve_subnets(data.get("SubnetIds") or [])
    if err:
        return err
    group.update(Subnets=subnets, VpcId=vpc_id)
    if "ReplicationSubnetGroupDescription" in data:
        group["ReplicationSubnetGroupDescription"] = data["ReplicationSubnetGroupDescription"]
    return _json({"ReplicationSubnetGroup": group})


def _delete_replication_subnet_group(data):
    identifier = data.get("ReplicationSubnetGroupIdentifier", "").lower()
    if identifier not in _subnet_groups:
        return _not_found(identifier)
    for instance in _instances.values():
        if instance["ReplicationSubnetGroup"]["ReplicationSubnetGroupIdentifier"] == identifier:
            return _error("InvalidResourceStateFault",
                          f"Cannot delete the subnet group '{identifier}' because at least one replication instance: "
                          f"{instance['ReplicationInstanceIdentifier']} is still using it.")
    del _subnet_groups[identifier]
    _tags.pop(f"subgrp:{identifier}", None)
    return _json({})


def _security_groups(data):
    return [{"Status": "active", "VpcSecurityGroupId": group} for group in data.get("VpcSecurityGroupIds") or []]


def _default_key_arn():
    key_id = uuid.uuid5(uuid.NAMESPACE_URL, f"dms:{get_account_id()}:{get_region()}")
    return f"arn:aws:kms:{get_region()}:{get_account_id()}:key/{key_id}"


def _create_replication_instance(data):
    from ministack.services import ec2

    identifier = data.get("ReplicationInstanceIdentifier", "").lower()
    if _has_identifier(_instances, "ReplicationInstanceIdentifier", identifier):
        return _error("ResourceAlreadyExistsFault", "The specified ReplicationInstance is already in use.")
    group_id = data.get("ReplicationSubnetGroupIdentifier", "").lower()
    group = _subnet_groups.get(group_id)
    if group is None:
        return _error("InvalidParameterValueException", f"Replication Subnet Group '{group_id}' does not exist.")
    err = _tag_error(data)
    if err:
        return err
    arn = _new_arn("rep")
    created = {
        "AvailabilityZone": group["Subnets"][0]["SubnetAvailabilityZone"]["Name"],
        "KmsKeyId": _default_key_arn(),
        "NetworkType": "IPV4",
        "PatchingPrecedence": 0,
        "PreferredMaintenanceWindow": "sun:11:15-sun:11:45",
        **_fields(data, "ReplicationSubnetGroupIdentifier", "VpcSecurityGroupIds"),
        "PendingModifiedValues": {},
        "ReplicationInstanceArn": arn,
        "ReplicationInstanceIdentifier": identifier,
        "ReplicationInstanceStatus": "creating",
        "ReplicationSubnetGroup": _fields(group, "SupportedNetworkTypes"),
        "VpcSecurityGroups": _security_groups(data),
    }
    address = ec2._random_ip("10.0")
    _instances[arn] = {
        **created,
        "InstanceCreateTime": int(time.time()),
        "ReplicationInstanceIpv6Addresses": [],
        "ReplicationInstancePrivateIpAddress": address,
        "ReplicationInstancePrivateIpAddresses": [address],
        "ReplicationInstancePublicIpAddresses": [],
        "ReplicationInstanceStatus": "available",
    }
    _tags[_tag_key(arn)] = list(data.get("Tags") or [])
    return _json({"ReplicationInstance": created})


def _describe_replication_instances(data):
    instances, err = _filtered(_instances, data, {"replication-instance-id": ["ReplicationInstanceIdentifier"]})
    if err:
        return err
    if data.get("Filters") and not instances:
        return _error("ResourceNotFoundFault", "No instances found matching provided filters")
    return _json({"ReplicationInstances": instances})


def _modify_replication_instance(data):
    arn = data.get("ReplicationInstanceArn", "")
    instance = _instances.get(arn)
    if instance is None:
        return _error("ResourceNotFoundFault", f"Replication Instance not found: {arn}")
    changes = _fields(data, "ReplicationInstanceArn", "ReplicationInstanceIdentifier", "ApplyImmediately",
                      "AllowMajorVersionUpgrade", "VpcSecurityGroupIds")
    response = {**instance, "PendingModifiedValues": changes}
    instance.update(changes)
    if "VpcSecurityGroupIds" in data:
        instance["VpcSecurityGroups"] = _security_groups(data)
    return _json({"ReplicationInstance": response})


def _delete_replication_instance(data):
    arn = data.get("ReplicationInstanceArn", "")
    instance = _instances.get(arn)
    if instance is None:
        return _error("ResourceNotFoundFault", f"Replication instance for {arn} not found.")
    if any(task["ReplicationInstanceArn"] == arn for task in _tasks.values()):
        return _error("InvalidResourceStateFault",
                      f"Replication Instance '{instance['ReplicationInstanceIdentifier']}' "
                      "has one or more replication tasks.")
    del _instances[arn]
    for key in [key for key, item in _connections.items() if item["ReplicationInstanceArn"] == arn]:
        del _connections[key]
    _tags.pop(_tag_key(arn), None)
    return _json({"ReplicationInstance": {**instance, "ReplicationInstanceStatus": "deleting"}})


def _update_endpoint(endpoint, data):
    connection = {key: data[key] for key in _CONNECTION_FIELDS if key in data}
    for settings in endpoint.values():
        if isinstance(settings, dict):
            settings.update(connection)
    for key, value in _fields(data, "EndpointArn", "EndpointIdentifier", "ExactSettings", "Password").items():
        if isinstance(value, dict):
            value = {name: setting for name, setting in {**endpoint.get(key, {}), **value}.items()
                     if not name.endswith("Password")}
            if "ServiceAccessRoleArn" in value:
                endpoint["ServiceAccessRoleArn"] = value["ServiceAccessRoleArn"]
        endpoint[key] = value
    endpoint["EndpointType"] = endpoint["EndpointType"].upper()
    if endpoint["EngineName"] in _ENGINE_DISPLAY_NAMES:
        endpoint["EngineDisplayName"] = _ENGINE_DISPLAY_NAMES[endpoint["EngineName"]]


def _create_endpoint(data):
    identifier = data.get("EndpointIdentifier", "").lower()
    if _has_identifier(_endpoints, "EndpointIdentifier", identifier):
        return _error("ResourceAlreadyExistsFault", f'ReplicationEndpoint "{identifier}" already in use.')
    err = _tag_error(data)
    if err:
        return err
    arn = _new_arn("endpoint")
    endpoint = {
        "EndpointArn": arn,
        "EndpointIdentifier": identifier,
        "IsReadOnly": False,
        "KmsKeyId": _default_key_arn(),
        "SslMode": "none",
        "Status": "active",
    }
    _update_endpoint(endpoint, data)
    if endpoint["EngineName"] == "s3":
        del endpoint["KmsKeyId"]
    _endpoints[arn] = endpoint
    _tags[_tag_key(arn)] = list(data.get("Tags") or [])
    return _json({"Endpoint": endpoint})


def _describe_endpoints(data):
    endpoints, err = _filtered(_endpoints, data, {
        "endpoint-id": ["EndpointIdentifier"], "endpoint-arn": ["EndpointArn"]})
    if err:
        return err
    if data.get("Filters") and not endpoints:
        return _error("ResourceNotFoundFault", "No Endpoints found matching provided filters")
    return _json({"Endpoints": endpoints})


def _modify_endpoint(data):
    endpoint = _endpoints.get(data.get("EndpointArn", ""))
    if endpoint is None:
        return _error("ResourceNotFoundFault", "Specified endpoint does not exist.")
    _update_endpoint(endpoint, data)
    return _json({"Endpoint": endpoint})


def _delete_endpoint(data):
    arn = data.get("EndpointArn", "")
    endpoint = _endpoints.get(arn)
    if endpoint is None:
        return _error("ResourceNotFoundFault", f"Endpoint for {arn} not found.")
    if any(arn in (task["SourceEndpointArn"], task["TargetEndpointArn"]) for task in _tasks.values()):
        return _error("InvalidResourceStateFault", f"Endpoint {arn} is part of one or more ReplicationTasks.")
    del _endpoints[arn]
    _tags.pop(_tag_key(arn), None)
    return _json({"Endpoint": {**endpoint, "Status": "deleting"}})


def _connect(instance_arn, endpoint_arn):
    connection = {
        "EndpointArn": endpoint_arn,
        "EndpointIdentifier": _endpoints[endpoint_arn]["EndpointIdentifier"],
        "ReplicationInstanceArn": instance_arn,
        "ReplicationInstanceIdentifier": _instances[instance_arn]["ReplicationInstanceIdentifier"],
        "Status": "successful",
    }
    _connections[f"{instance_arn} {endpoint_arn}"] = connection
    return connection


def _test_connection(data):
    endpoint_arn = data.get("EndpointArn")
    if endpoint_arn not in _endpoints:
        return _error("ResourceNotFoundFault", f"The specified endpoint: {endpoint_arn} does not exist")
    if data.get("ReplicationInstanceArn") not in _instances:
        return _error("ResourceNotFoundFault", "Can't find replication instance.")
    connection = _connect(data["ReplicationInstanceArn"], endpoint_arn)
    return _json({"Connection": {**connection, "Status": "testing"}})


def _describe_connections(data):
    connections, err = _filtered(_connections, data, {
        "endpoint-arn": ["EndpointArn"],
        "replication-instance-arn": ["ReplicationInstanceArn"]})
    return err or _json({"Connections": connections})


def _create_replication_task(data):
    identifier = data.get("ReplicationTaskIdentifier", "").lower()
    if _has_identifier(_tasks, "ReplicationTaskIdentifier", identifier):
        return _error("ResourceAlreadyExistsFault", f'ReplicationTask "{identifier}" already in use.')
    instance_arn = data.get("ReplicationInstanceArn")
    if instance_arn not in _instances:
        return _error("InvalidParameterValueException", f"Replication Instance ARN:{instance_arn} does not exist")
    for endpoint_arn in (data.get("SourceEndpointArn"), data.get("TargetEndpointArn")):
        if endpoint_arn not in _endpoints:
            return _error("ResourceNotFoundFault", f"Endpoint ARN:{endpoint_arn} does not exist")
    err = _tag_error(data)
    if err:
        return err
    arn = _new_arn("task")
    _tasks[arn] = {
        **_fields(data, "ResourceIdentifier"),
        "ReplicationTaskArn": arn,
        "ReplicationTaskCreationDate": int(time.time()),
        "ReplicationTaskIdentifier": identifier,
        "Status": "ready",
    }
    for endpoint_arn in (data["SourceEndpointArn"], data["TargetEndpointArn"]):
        _connect(instance_arn, endpoint_arn)
    _tags[_tag_key(arn)] = list(data.get("Tags") or [])
    return _json({"ReplicationTask": {**_tasks[arn], "Status": "creating"}})


def _describe_replication_tasks(data):
    tasks, err = _filtered(_tasks, data, {
        "replication-task-id": ["ReplicationTaskIdentifier"],
        "replication-task-arn": ["ReplicationTaskArn"],
        "endpoint-arn": ["SourceEndpointArn", "TargetEndpointArn"]})
    if err:
        return err
    if data.get("Filters") and not tasks:
        if any(f.get("Name") == "endpoint-arn" for f in data["Filters"]):
            return _error("ResourceNotFoundFault", "No Replication Tasks found using filtered Endpoints.")
        if any(f.get("Name") == "replication-task-arn" for f in data["Filters"]):
            return _error("ResourceNotFoundFault", "No tasks found using provided filter.")
        return _error("ResourceNotFoundFault", "No Tasks found matching provided filters")
    hidden = ("ReplicationTaskSettings", "TableMappings") if data.get("WithoutSettings") else ()
    response = _json({"ReplicationTasks": [
        {key: value for key, value in task.items() if key not in hidden} for task in tasks]})
    for task in tasks:
        if task["Status"] == "running" and task["MigrationType"] == "full-load":
            _stop_task(task, "Stop Reason FULL_LOAD_ONLY_FINISHED")
    return response


def _without_stats(task):
    return {key: value for key, value in task.items() if key != "ReplicationTaskStats"}


def _selected_tables(task):
    rules = json.loads(task["TableMappings"]).get("rules", [])
    return [rule["object-locator"] for rule in rules
            if rule.get("rule-type") == "selection" and rule.get("rule-action") == "explicit"
            and {"schema-name", "table-name"} <= set(rule.get("object-locator", {}))]


def _start_replication_task(data):
    arn = data.get("ReplicationTaskArn", "")
    task = _tasks.get(arn)
    if task is None:
        return _error("ResourceNotFoundFault", f"Replication Task does not exist for Arn : {arn}")
    if task["Status"] == "running":
        return _error("InvalidResourceStateFault",
                      "Task cannot be started, please wait for the task to be stopped")
    tables = _selected_tables(task)
    now = int(time.time())
    if "CdcStartPosition" in data:
        task["CdcStartPosition"] = data["CdcStartPosition"]
    task.pop("StopReason", None)
    task["ReplicationTaskStartDate"] = now
    answer = _without_stats(task)
    previous = task.get("ReplicationTaskStats", {})
    task["Status"] = "running"
    task["ReplicationTaskStats"] = {
        "FreshStartDate": now,
        **previous,
        "ElapsedTimeMillis": 0,
        "FullLoadProgressPercent": 100,
        "StartDate": now,
        "TablesErrored": 0,
        "TablesLoaded": len(tables),
        "TablesLoading": 0,
        "TablesQueued": 0,
    }
    if task["MigrationType"] == "full-load":
        task["ReplicationTaskStats"].update(FullLoadStartDate=now, FullLoadFinishDate=now)
    return _json({"ReplicationTask": {**answer, "Status": "starting"}})


def _stop_task(task, reason):
    task["Status"] = "stopped"
    task["StopReason"] = reason
    task["ReplicationTaskStats"]["StopDate"] = int(time.time())


def _stop_replication_task(data):
    arn = data.get("ReplicationTaskArn", "")
    task = _tasks.get(arn)
    if task is None:
        return _error("ResourceNotFoundFault", f"Replication Task ARN:{arn} does not exist")
    if task["Status"] != "running":
        return _error("InvalidResourceStateFault", f"Replication Task: {arn} is currently not running.")
    answer = _without_stats(task)
    _stop_task(task, "Stop Reason NORMAL")
    return _json({"ReplicationTask": {**answer, "Status": "stopping"}})


def _describe_table_statistics(data):
    arn = data.get("ReplicationTaskArn", "")
    task = _tasks.get(arn)
    if task is None:
        return _error("ResourceNotFoundFault", f"Replication task (ARN) '{arn}' not found")
    stats = task.get("ReplicationTaskStats")
    tables = _selected_tables(task) if stats else []
    return _json({"ReplicationTaskArn": arn, "TableStatistics": [{
        **_TABLE_STATISTICS,
        "SchemaName": table["schema-name"],
        "TableName": table["table-name"],
        "FullLoadStartTime": stats["FreshStartDate"],
        "FullLoadEndTime": stats["FreshStartDate"],
        "LastUpdateTime": stats["StartDate"],
    } for table in tables]})


def _modify_replication_task(data):
    arn = data.get("ReplicationTaskArn", "")
    task = _tasks.get(arn)
    if task is None:
        return _error("ResourceNotFoundFault", f"Replication Task does not exist for Arn : {arn}")
    task.update(_fields(data, "ReplicationTaskIdentifier"))
    return _json({"ReplicationTask": {**_without_stats(task), "Status": "modifying"}})


def _delete_replication_task(data):
    arn = data.get("ReplicationTaskArn", "")
    task = _tasks.pop(arn, None)
    if task is None:
        return _error("ResourceNotFoundFault", f"Replication Task for {arn} not found.")
    _tags.pop(_tag_key(arn), None)
    return _json({"ReplicationTask": {**_without_stats(task), "Status": "deleting"}})


def _tagged_resource(data):
    arn = data.get("ResourceArn", "")
    try:
        parsed = parse_arn(arn)
    except ArnParseError:
        return None, _error("InvalidParameterValueException", f"Invalid resource name:  {arn}")
    if parsed.region != get_region() or parsed.account_id not in ("", get_account_id()):
        return None, _error("InvalidParameterValueException", f"Invalid value {arn} for ResourceArn")
    key = parsed.resource
    if key in _tags:
        return key, None
    resource_type = _TAGGED_TYPES.get(key.split(":")[0])
    if resource_type:
        return None, _error("ResourceNotFoundFault",
                            f"Could not find a {resource_type} matching the resource name: {arn}")
    return None, _error("InvalidParameterValueException",
                        f"Unable to find a subnet group matching the resource name: {arn}")


def _list_tags_for_resource(data):
    key, err = _tagged_resource(data)
    return err or _json({"TagList": _tags[key]})


def _add_tags_to_resource(data):
    key, err = _tagged_resource(data)
    if err:
        return err
    err = _tag_error(data)
    if err:
        return err
    tags = {t["Key"]: t.get("Value", "") for t in _tags[key]}
    tags.update({t["Key"]: t.get("Value", "") for t in data.get("Tags") or []})
    _tags[key] = [{"Key": k, "Value": v} for k, v in tags.items()]
    return _json({})


def _remove_tags_from_resource(data):
    key, err = _tagged_resource(data)
    if err:
        return err
    keys = set(data.get("TagKeys") or [])
    _tags[key] = [t for t in _tags[key] if t["Key"] not in keys]
    return _json({})


_HANDLERS = {
    "CreateReplicationSubnetGroup": _create_replication_subnet_group,
    "DescribeReplicationSubnetGroups": _describe_replication_subnet_groups,
    "ModifyReplicationSubnetGroup": _modify_replication_subnet_group,
    "DeleteReplicationSubnetGroup": _delete_replication_subnet_group,
    "CreateReplicationInstance": _create_replication_instance,
    "DescribeReplicationInstances": _describe_replication_instances,
    "ModifyReplicationInstance": _modify_replication_instance,
    "DeleteReplicationInstance": _delete_replication_instance,
    "CreateEndpoint": _create_endpoint,
    "DescribeEndpoints": _describe_endpoints,
    "ModifyEndpoint": _modify_endpoint,
    "DeleteEndpoint": _delete_endpoint,
    "CreateReplicationTask": _create_replication_task,
    "DescribeReplicationTasks": _describe_replication_tasks,
    "ModifyReplicationTask": _modify_replication_task,
    "DeleteReplicationTask": _delete_replication_task,
    "StartReplicationTask": _start_replication_task,
    "StopReplicationTask": _stop_replication_task,
    "DescribeTableStatistics": _describe_table_statistics,
    "TestConnection": _test_connection,
    "DescribeConnections": _describe_connections,
    "ListTagsForResource": _list_tags_for_resource,
    "AddTagsToResource": _add_tags_to_resource,
    "RemoveTagsFromResource": _remove_tags_from_resource,
}


async def handle_request(method, path, headers, body, query_params):
    target = headers.get("x-amz-target", "")
    action = target.split(".")[-1] if "." in target else ""
    try:
        data = json.loads(body) if body else {}
    except json.JSONDecodeError:
        return _error("SerializationException", "Invalid JSON")
    handler = _HANDLERS.get(action)
    if handler is None:
        return _error("UnknownOperationException", f"Unknown operation {action}")
    return handler(data)
