"""gateway-admin: create tenants, issue and revoke API keys.

Installed as the `gateway-admin` command (see [project.scripts] in the
gateway's pyproject.toml). It talks to the same Redis as the gateway, read
from GATEWAY_REDIS_URL, so on the local stack it runs inside the gateway
container, where that variable is already set:

    make admin ARGS="set-tenant demo --tokens-per-minute 20000"
    make admin ARGS="create-key demo"
    make admin ARGS="list"
    make admin ARGS="revoke-key key_xxxxxxxx"

Why a CLI and not an HTTP admin API: an admin endpoint would be one more
thing on the network to protect (with its own credentials to manage), for a
job done a handful of times. A command that needs shell access to the
gateway's host reuses the strongest access control already there. An admin
API can come later if self-service key creation is ever needed.

Walkthrough: docs/walkthroughs/phase-1-budgets.md.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence

import redis.asyncio as redis

from gateway.config import Settings
from gateway.tenants import TenantStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gateway-admin",
        description="Manage gateway tenants and API keys (stored in Redis).",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    set_tenant = commands.add_parser(
        "set-tenant", help="create a tenant, or change an existing one's budget"
    )
    set_tenant.add_argument("tenant_id", help="e.g. demo, team-a, loadtest")
    set_tenant.add_argument(
        "--tokens-per-minute",
        type=int,
        required=True,
        help="sustained token budget (prompt + answer tokens)",
    )
    set_tenant.add_argument(
        "--burst",
        type=int,
        help="most tokens usable at once after an idle spell "
        "(default: one minute's worth)",
    )

    create_key = commands.add_parser(
        "create-key", help="issue a new API key; it is printed once, never again"
    )
    create_key.add_argument("tenant_id")

    revoke_key = commands.add_parser(
        "revoke-key", help="delete a key by its id; works on the next request"
    )
    revoke_key.add_argument("key_id", help="e.g. key_xxxxxxxx, from `list`")

    commands.add_parser("list", help="tenants, their budgets and key ids")
    return parser


async def run(args: argparse.Namespace, store: TenantStore) -> int:
    """Carry out one parsed command. Returns the process exit code."""
    if args.command == "set-tenant":
        tenant = await store.set_tenant(
            args.tenant_id, tokens_per_minute=args.tokens_per_minute, burst=args.burst
        )
        print(
            f"Tenant {tenant.id}: {tenant.tokens_per_minute} tokens/minute, "
            f"burst {tenant.burst}"
        )
    elif args.command == "create-key":
        issued = await store.create_key(args.tenant_id)
        # The one place a key is ever shown. stdout only: never logged.
        print(f"Key id: {issued.key_id}")
        print(f"API key (shown once, store it now): {issued.key}")
    elif args.command == "revoke-key":
        if not await store.revoke_key(args.key_id):
            print(f"No key with id {args.key_id}", file=sys.stderr)
            return 1
        print(f"Revoked {args.key_id}")
    elif args.command == "list":
        tenants = await store.list_tenants()
        if not tenants:
            print("No tenants yet. Create one with set-tenant.")
        for tenant, key_ids in tenants:
            keys = ", ".join(key_ids) or "no keys"
            print(
                f"{tenant.id}: {tenant.tokens_per_minute} tokens/minute, "
                f"burst {tenant.burst}; {keys}"
            )
    return 0


async def _main(argv: Sequence[str] | None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()
    if settings.redis_url is None:
        print("GATEWAY_REDIS_URL is not set", file=sys.stderr)
        return 2
    client = redis.Redis.from_url(str(settings.redis_url), decode_responses=True)
    try:
        return await run(args, TenantStore(client))
    except ValueError as exc:
        # Bad input (an invalid tenant id, an unknown tenant): a message, not
        # a traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        await client.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point of the `gateway-admin` command."""
    return asyncio.run(_main(argv))


if __name__ == "__main__":
    sys.exit(main())
