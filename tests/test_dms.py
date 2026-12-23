import uuid

import pytest
from botocore.exceptions import ClientError


@pytest.fixture
def network(ec2):
    region = ec2.meta.region_name
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnets = [ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{n}.0/24", AvailabilityZone=f"{region}{az}")
               ["Subnet"]["SubnetId"] for n, az in enumerate("abc", 1)]
    yield vpc, subnets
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
    assert message.startswith(f"Some of the subnet id(s) are invalid: [{', '.join(sorted([subnets[0], unknown]))}]:"
                              f"The subnet ID '{unknown}' does not exist")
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
