import uuid

import pytest
from botocore.exceptions import ClientError


@pytest.fixture
def network(ec2):
    region = ec2.meta.region_name
    vpcs = [ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"] for _ in range(2)]
    subnets = [ec2.create_subnet(VpcId=vpcs[0], CidrBlock=cidr, AvailabilityZone=f"{region}{az}")["Subnet"]["SubnetId"]
               for az, cidr in (("a", "10.0.1.0/24"), ("b", "10.0.2.0/24"))]
    other = ec2.create_subnet(VpcId=vpcs[1], CidrBlock="10.0.1.0/24", AvailabilityZone=f"{region}a")["Subnet"]["SubnetId"]
    yield vpcs, subnets, other
    for subnet in subnets + [other]:
        ec2.delete_subnet(SubnetId=subnet)
    for vpc in vpcs:
        ec2.delete_vpc(VpcId=vpc)


def _error(exc):
    return exc.value.response["Error"]["Code"], exc.value.response["Error"]["Message"]


def test_dms_replication_subnet_group_lifecycle(dms, network):
    vpcs, subnets, _ = network
    region = dms.meta.region_name
    gid = f"sg-{uuid.uuid4().hex[:8]}"
    arn = f"arn:aws:dms:{region}:000000000000:subgrp:{gid}"
    created = dms.create_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="example",
        SubnetIds=subnets, Tags=[{"Key": "Name", "Value": "example"}])["ReplicationSubnetGroup"]
    assert created == {
        "IsReadOnly": False,
        "ReplicationSubnetGroupDescription": "example",
        "ReplicationSubnetGroupIdentifier": gid,
        "SubnetGroupStatus": "Complete",
        "Subnets": [{"SubnetAvailabilityZone": {"Name": f"{region}{az}"}, "SubnetIdentifier": subnet,
                     "SubnetStatus": "Active"} for az, subnet in zip("ab", subnets)],
        "SupportedNetworkTypes": ["IPV4"],
        "VpcId": vpcs[0],
    }

    def describe(identifier):
        return dms.describe_replication_subnet_groups(
            Filters=[{"Name": "replication-subnet-group-id", "Values": [identifier]}])["ReplicationSubnetGroups"]

    assert describe(gid) == [created]
    assert describe(f"{gid}-missing") == []

    assert dms.list_tags_for_resource(ResourceArn=arn)["TagList"] == [{"Key": "Name", "Value": "example"}]
    dms.add_tags_to_resource(ResourceArn=arn, Tags=[{"Key": "Extra", "Value": "one"}])
    assert dms.list_tags_for_resource(ResourceArn=arn)["TagList"] == [
        {"Key": "Name", "Value": "example"}, {"Key": "Extra", "Value": "one"}]
    dms.remove_tags_from_resource(ResourceArn=arn, TagKeys=["Name"])
    assert dms.list_tags_for_resource(ResourceArn=arn)["TagList"] == [{"Key": "Extra", "Value": "one"}]

    modified = dms.modify_replication_subnet_group(
        ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="changed",
        SubnetIds=subnets)["ReplicationSubnetGroup"]
    assert modified["ReplicationSubnetGroupDescription"] == "changed"
    dms.modify_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid, SubnetIds=subnets[:1])
    assert describe(gid)[0]["ReplicationSubnetGroupDescription"] == "changed"
    assert [s["SubnetIdentifier"] for s in describe(gid)[0]["Subnets"]] == subnets[:1]

    with pytest.raises(ClientError) as exc:
        dms.create_replication_subnet_group(
            ReplicationSubnetGroupIdentifier=gid, ReplicationSubnetGroupDescription="example", SubnetIds=subnets)
    assert _error(exc) == ("ResourceAlreadyExistsFault", f"The Replication Subnet Group '{gid}' already exists.")

    dms.delete_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid)
    assert describe(gid) == []
    with pytest.raises(ClientError) as exc:
        dms.delete_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid)
    assert _error(exc) == ("ResourceNotFoundFault", f"Replication Subnet Group '{gid}' does not exist.")
    with pytest.raises(ClientError) as exc:
        dms.modify_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid, SubnetIds=subnets)
    assert _error(exc) == ("ResourceNotFoundFault", f"Replication Subnet Group '{gid}' does not exist.")
    with pytest.raises(ClientError) as exc:
        dms.list_tags_for_resource(ResourceArn=arn)
    assert _error(exc) == ("InvalidParameterValueException",
                           f"Unable to find a subnet group matching the resource name: {arn}")


def test_dms_replication_subnet_group_rejects_unknown_and_cross_vpc_subnets(dms, network):
    vpcs, subnets, other = network
    gid = f"sg-{uuid.uuid4().hex[:8]}"
    missing = "subnet-0123456789abcdef0"
    with pytest.raises(ClientError) as exc:
        dms.create_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid,
                                            ReplicationSubnetGroupDescription="example",
                                            SubnetIds=[subnets[0], missing])
    code, message = _error(exc)
    assert code == "ResourceNotFoundFault"
    assert message.startswith(f"Some of the subnet id(s) are invalid: [{', '.join(sorted([subnets[0], missing]))}]:"
                              f"The subnet ID '{missing}' does not exist")

    with pytest.raises(ClientError) as exc:
        dms.create_replication_subnet_group(ReplicationSubnetGroupIdentifier=gid,
                                            ReplicationSubnetGroupDescription="example",
                                            SubnetIds=[subnets[0], other])
    code, message = _error(exc)
    assert code == "InvalidParameterValueException"
    assert message == f"Subnet has different VPC Id: {vpcs[0]} than{vpcs[1]}"
    assert dms.describe_replication_subnet_groups(
        Filters=[{"Name": "replication-subnet-group-id", "Values": [gid]}])["ReplicationSubnetGroups"] == []
