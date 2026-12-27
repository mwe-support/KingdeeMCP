"""Same-grant in-flight reads. Only metadata can outlive an operation."""
import asyncio
import copy
import hashlib
import hmac
import secrets
from contextvars import ContextVar
import json
import re
import time
from collections import OrderedDict
from . import metrics


_scope_key = secrets.token_bytes(32)
scope = ContextVar("authenticated_read_scope", default=None)


def request_scope(headers):
    values = [v for k,v in headers.items() if k.lower()=="authorization"]
    if len(values)!=1 or not values[0]:
        return None
    # Never written to logs. Used only after the standard authentication checks.
    return hmac.digest(_scope_key, values[0].encode(), "sha256").hex()


def normalize(args, raw):
    form = args["form_id"].strip().lower()
    if form == "bd_material":
        if "order_string" not in raw:
            args["order_string"] = "FMaterialId DESC"
        if "field_keys" not in raw:
            args["field_keys"] = "FMaterialId,FNumber,FName,FSpecification"
    fields = args["field_keys"].split(",")
    if form == "bd_material" and re.search(r"(?:^|,)\s*fid(?:\s|,|$)", args["order_string"], re.I):
        raise ValueError("BD_Material sort key is FMaterialId; omit order_string or supply a material field")
    if not form or any(not x.strip() or any(c in x for c in "\n\r\0") for x in fields):
        raise ValueError("empty form or invalid field list")
    if "bill_numbers" in args:
        values = args.pop("bill_numbers")
        if (form not in ("pur_purchaseorder", "sal_saleorder")
                or args.get("filter_string") or not 1 <= len(values) <= 50
                or not isinstance(raw.get("bill_numbers"), list)
                or not all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_.\u3400-\u4dbf\u4e00-\u9fff-]{1,64}", s) for s in values)):
            raise ValueError("invalid bill_numbers")
        args["filter_string"] = "FBillNo IN (" + ",".join("'" + v + "'" for v in dict.fromkeys(values)) + ")"


class Reads:
    def __init__(self):
        self.pending = {}
        self.metadata = OrderedDict()

    async def call(self, name, args, ctx, handler):
        grant = getattr(ctx, "grant", None)
        if (not grant and not scope.get()) or name not in ("kingdee_query_bills", "kingdee_get_fields", "kingdee_query_materials"):
            return await handler(args, ctx)
        meta = name == "kingdee_get_fields"
        # Restrict coalescing to the same exact verified identity, grant and request.
        key = hashlib.sha256(json.dumps([ctx.operator, ctx.kingdee_username,
            ctx.expected_user_id, ctx.center_id, ctx.binding_version, sorted(ctx.allowed_tools),
            [grant.family,grant.client,grant.access_hash,grant.binding] if grant else scope.get(), name, args],
            sort_keys=True, separators=(",", ":")).encode()).digest()
        if meta and key in self.metadata:
            deadline, value = self.metadata.pop(key)
            if time.monotonic() < deadline:
                self.metadata[key] = deadline, value
                metrics.mark("metadata_hit")
                return json.loads(value)
        if key in self.pending:
            metrics.mark("joined_read")
            return copy.deepcopy(await asyncio.shield(self.pending[key]))
        loop = asyncio.get_running_loop()
        fut = self.pending[key] = loop.create_future()
        try:
            result = await handler(args, ctx)
            if meta and result.get("metadata", {}).get("available") is True:
                data = json.dumps(result, ensure_ascii=False).encode()
                if len(data) <= 65536:
                    self.metadata[key] = time.monotonic()+30, data
                    while len(self.metadata) > 32:
                        self.metadata.popitem(last=False)
            fut.set_result(result)
            return result
        except asyncio.CancelledError:
            fut.set_exception(TimeoutError("shared read interrupted"))
            fut.exception()
            raise
        except Exception as exc:
            fut.set_exception(exc)
            fut.exception()
            raise
        finally:
            self.pending.pop(key, None)
