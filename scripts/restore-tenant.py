#!/usr/bin/env python3
"""Copy one restaurant's rows from a restored table back into the live one
(infrastructure/docs/RESTORE.md, path A).

    python scripts/restore-tenant.py --source dev-menu-restore --target dev-menu --tenant <tenantId>
    ... --apply                      # write (without it: counts only)
    ... --apply --force              # also overwrite rows changed after the restore point
    ... --prefix MENU#<menuItemId>   # only sort keys starting with this

The source is the table restored to a point in time, named
"<target>-<anything>". A row missing in the target is written back. A row that
differs was changed after the restore point and is left alone without --force.
Nothing is ever deleted. Only the tables in ALLOWED_TABLES are accepted.

The published layout is one unit: a mix of old and new rows stops the online
booking. A location is only restored there when its remaining rows are untouched
since the restore point and no layout change was waiting; otherwise its rows
are counted as blocked, also with --force.

Prints counts per item type only. Uses your current AWS credentials; check the
account first:
    aws sts get-caller-identity
"""

import argparse
import re
import sys
import time
from collections import Counter

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

# Tables whose rows are safe to copy back one by one. Extend only after checking
# that a copied row cannot send a message, move money or bring back a guest.
ALLOWED_TABLES = tuple(f"{env}{name}" for env in ("", "dev-")
                       for name in ("menu", "live-layout-element", "published-layout-snapshot"))
# Rows of one location that only work together.
WHOLE_TABLES = ("published-layout-snapshot", "dev-published-layout-snapshot")
# Short-lived rows of the running system, never brought back.
TRANSIENT_PREFIXES = ("LOCK#", "CODELOCK#", "HOLD#", "COUNTER#")


def item_type(sk):
    if re.fullmatch(r"LAYOUT#v\d+", sk):
        return "LAYOUT#v"
    return sk.rsplit("#", 1)[0]


def query_all(table, condition):
    request = {"KeyConditionExpression": condition, "ConsistentRead": True}
    while True:
        page = table.query(**request)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _fits_whole(source, target, condition):
    """The target holds only rows equal to the source's, and the source has no
    layout change waiting (its one-time schedule does not come back)."""
    old = {row["SK"]: row for row in query_all(source, condition)}
    return (all(old.get(row["SK"]) == row for row in query_all(target, condition))
            and not any("pendingVersion" in row for row in old.values()))


def _put(target, row, current):
    """Write `row` only if the target still holds `current` (None: no row)."""
    condition = Attr("PK").not_exists()
    if current is not None:
        fields = [Attr(name).eq(value) for name, value in current.items() if name not in ("PK", "SK")]
        condition = Attr("PK").exists()
        for field in fields:
            condition &= field
    try:
        target.put_item(Item=row, ConditionExpression=condition)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False
    return True


def restore(source, target, location_ids, prefix="", apply=False, force=False, now=None):
    """Counter of (item type, outcome). Outcomes: missing and overwrite are
    written with apply; same, newer (kept), transient and blocked never are;
    raced means the target row changed while this ran."""
    now = time.time() if now is None else now
    counts = Counter()
    for location_id in location_ids:
        condition = Key("PK").eq(f"LOCATION#{location_id}")
        if prefix:
            condition &= Key("SK").begins_with(prefix)
        blocked = target.name in WHOLE_TABLES and not _fits_whole(source, target, condition)
        for row in query_all(source, condition):
            kind = item_type(row["SK"])
            if row["SK"].startswith(TRANSIENT_PREFIXES) or ("ttl" in row and row["ttl"] <= now):
                counts[kind, "transient"] += 1
                continue
            # A stored notice would send the guest's message again.
            row.pop("notice", None)
            current = target.get_item(Key={"PK": row["PK"], "SK": row["SK"]},
                                      ConsistentRead=True).get("Item")
            if current is None:
                outcome = "missing"
            elif {k: v for k, v in current.items() if k != "notice"} == row:
                outcome = "same"
            else:
                outcome = "overwrite" if force else "newer"
            if blocked and outcome != "same":
                outcome = "blocked"
            if apply and outcome in ("missing", "overwrite") and not _put(target, row, current):
                outcome = "raced"
            counts[kind, outcome] += 1
    return counts


def location_ids_of(locations, tenant_id):
    condition = Key("PK").eq(f"TENANT#{tenant_id}") & Key("SK").begins_with("LOCATION#")
    return [row["SK"].removeprefix("LOCATION#") for row in query_all(locations, condition)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, help="the restored table")
    parser.add_argument("--target", required=True, help="the live table")
    parser.add_argument("--tenant", required=True, help="tenantId")
    parser.add_argument("--prefix", default="", help="only sort keys starting with this")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--force", action="store_true", help="overwrite rows changed after the restore point")
    args = parser.parse_args(argv)
    if args.target not in ALLOWED_TABLES:
        parser.error(f"--target must be one of: {', '.join(ALLOWED_TABLES)}")
    if not args.source.startswith(args.target + "-"):
        parser.error(f"--source must be a restored copy named {args.target}-<anything>")
    if args.prefix and args.target in WHOLE_TABLES:
        parser.error("--prefix cannot be used with the published layout: its rows only work together")

    dynamodb = boto3.resource("dynamodb")
    env = "dev-" if args.target.startswith("dev-") else ""
    location_ids = location_ids_of(dynamodb.Table(f"{env}location"), args.tenant)
    if not location_ids:
        print("no locations for this tenant in the location table")
        return 1
    counts = restore(dynamodb.Table(args.source), dynamodb.Table(args.target), location_ids,
                     args.prefix, args.apply, args.force)

    print("APPLIED" if args.apply else "DRY RUN, nothing written")
    print(f"locations: {len(location_ids)}")
    for (kind, outcome), number in sorted(counts.items()):
        print(f"{kind:24} {outcome:10} {number}")
    print("Now run again every guest erasure made after the restore point.")
    return 1 if any(outcome in ("raced", "blocked") for _, outcome in counts) else 0


if __name__ == "__main__":
    sys.exit(main())
