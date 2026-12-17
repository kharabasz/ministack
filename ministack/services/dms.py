"""
AWS Database Migration Service: replication subnet groups (#2969).

CreateReplicationSubnetGroup, DescribeReplicationSubnetGroups, ModifyReplicationSubnetGroup,
DeleteReplicationSubnetGroup, and ListTagsForResource, AddTagsToResource and
RemoveTagsFromResource on a group's ARN. No replication instances, endpoints or tasks.
Shapes follow a us-east-2 capture (2026-12-11).
"""

import copy
import json
import logging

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
_tags = AccountRegionScopedDict()


def reset():
    _subnet_groups.clear()
    _tags.clear()


def get_state():
    return copy.deepcopy({"subnet_groups": _subnet_groups, "tags": _tags})


def load_persisted_state(data):
    _subnet_groups.update(data.get("subnet_groups", {}))
    _tags.update(data.get("tags", {}))


def _json(body):
    return json_response(body, content_type=_CONTENT_TYPE)


def _error(code, message):
    return error_response_json(code, message, 400, content_type=_CONTENT_TYPE)


def _not_found(identifier):
    return _error("ResourceNotFoundFault", f"Replication Subnet Group '{identifier}' does not exist.")


def _resolve_subnets(subnet_ids):
    from ministack.services import ec2

    ec2._ensure_defaults_initialized()
    for subnet_id in subnet_ids:
        if subnet_id not in ec2._subnets:
            return None, None, _error(
                "ResourceNotFoundFault",
                f"Some of the subnet id(s) are invalid: [{', '.join(sorted(subnet_ids))}]:"
                f"The subnet ID '{subnet_id}' does not exist")
    subnets = [ec2._subnets[subnet_id] for subnet_id in subnet_ids]
    vpc_id = subnets[0]["VpcId"] if subnets else ""
    for subnet in subnets:
        if subnet["VpcId"] != vpc_id:
            return None, None, _error("InvalidParameterValueException",
                                      f"Subnet has different VPC Id: {vpc_id} than{subnet['VpcId']}")
    return [{
        "SubnetAvailabilityZone": {"Name": subnet.get("AvailabilityZone", f"{get_region()}a")},
        "SubnetIdentifier": subnet["SubnetId"],
        "SubnetStatus": "Active",
    } for subnet in subnets], vpc_id, None


def _create_replication_subnet_group(data):
    identifier = data.get("ReplicationSubnetGroupIdentifier", "")
    if identifier in _subnet_groups:
        return _error("ResourceAlreadyExistsFault",
                      f"The Replication Subnet Group '{identifier}' already exists.")
    subnets, vpc_id, err = _resolve_subnets(data.get("SubnetIds") or [])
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
    _tags[identifier] = list(data.get("Tags") or [])
    return _json({"ReplicationSubnetGroup": _subnet_groups[identifier]})


def _describe_replication_subnet_groups(data):
    groups = list(_subnet_groups.values())
    for f in data.get("Filters") or []:
        if f.get("Name") == "replication-subnet-group-id":
            groups = [g for g in groups if g["ReplicationSubnetGroupIdentifier"] in (f.get("Values") or [])]
    return _json({"ReplicationSubnetGroups": groups})


def _modify_replication_subnet_group(data):
    identifier = data.get("ReplicationSubnetGroupIdentifier", "")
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
    identifier = data.get("ReplicationSubnetGroupIdentifier", "")
    if _subnet_groups.pop(identifier, None) is None:
        return _not_found(identifier)
    _tags.pop(identifier, None)
    return _json({})


def _tagged_group(data):
    arn = data.get("ResourceArn", "")
    identifier = arn.split(":subgrp:", 1)[-1]
    if identifier not in _subnet_groups:
        return None, _error("InvalidParameterValueException",
                            f"Unable to find a subnet group matching the resource name: {arn}")
    return identifier, None


def _list_tags_for_resource(data):
    identifier, err = _tagged_group(data)
    return err or _json({"TagList": _tags.get(identifier) or []})


def _add_tags_to_resource(data):
    identifier, err = _tagged_group(data)
    if err:
        return err
    tags = {t["Key"]: t.get("Value", "") for t in _tags.get(identifier) or []}
    tags.update({t["Key"]: t.get("Value", "") for t in data.get("Tags") or []})
    _tags[identifier] = [{"Key": k, "Value": v} for k, v in tags.items()]
    return _json({})


def _remove_tags_from_resource(data):
    identifier, err = _tagged_group(data)
    if err:
        return err
    keys = set(data.get("TagKeys") or [])
    _tags[identifier] = [t for t in _tags.get(identifier) or [] if t["Key"] not in keys]
    return _json({})


_HANDLERS = {
    "CreateReplicationSubnetGroup": _create_replication_subnet_group,
    "DescribeReplicationSubnetGroups": _describe_replication_subnet_groups,
    "ModifyReplicationSubnetGroup": _modify_replication_subnet_group,
    "DeleteReplicationSubnetGroup": _delete_replication_subnet_group,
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
