"""Blanket Run backend: intake -> match -> claim -> cancel/reassign. One Lambda, HTTP API."""
import json, os, re, time, uuid
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

ddb = boto3.resource("dynamodb")
requests_t = ddb.Table(os.environ["REQUESTS_TABLE"])
stock_t = ddb.Table(os.environ["STOCK_TABLE"])
bedrock = boto3.client("bedrock-runtime")
MODEL_ID = os.environ["MODEL_ID"]

SYSTEM = (
    "You extract shelter blanket/jacket requests from messy volunteer messages "
    "(English, Hindi, Telugu or mixed). Reply with JSON only, no prose, no code fences: "
    '{"shelter": str|null, "item": "blanket"|"jacket"|"other", "quantity": int|null, '
    '"urgency": "low"|"med"|"high", "deadline": str|null}. '
    "Use null for anything missing. Never invent values."
)


# ---------- helpers ----------
def _json(o):
    if isinstance(o, Decimal):
        return int(o) if o % 1 == 0 else float(o)
    raise TypeError


def resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"},
            "body": json.dumps(body, default=_json)}


def parse_message(text):
    out = bedrock.converse(
        modelId=MODEL_ID,
        system=[{"text": SYSTEM}],
        messages=[{"role": "user", "content": [{"text": text}]}],
        inferenceConfig={"maxTokens": 300, "temperature": 0},
    )
    raw = out["output"]["message"]["content"][0]["text"].strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw).strip()
    return json.loads(raw)


def reserve(item, qty, exclude=None):
    """Pick the best collection point and reserve stock. Returns (point_id, point_name, got, why)."""
    rows = stock_t.scan(FilterExpression=Attr("item").eq(item) & Attr("qty").gt(0))["Items"]
    rows = [r for r in rows if r["id"] != exclude] or rows  # fall back if nothing else exists
    if not rows:
        return None, None, 0, "No stock of this item at any collection point"
    enough = sorted([r for r in rows if r["qty"] >= qty], key=lambda r: r["qty"])
    if enough:
        pick, why = enough[0], f"Closest fit: {pick_name(enough[0])} has enough stock without draining the biggest pile"
    else:
        pick = sorted(rows, key=lambda r: -r["qty"])[0]
        why = f"No single point has {qty}; {pick_name(pick)} has the most ({int(pick['qty'])}) - partial fill"
    got = min(qty, int(pick["qty"]))
    try:
        stock_t.update_item(
            Key={"id": pick["id"]},
            UpdateExpression="SET qty = qty - :g",
            ConditionExpression="qty >= :g",
            ExpressionAttributeValues={":g": got},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return reserve(item, qty, exclude)  # someone else took it; retry
        raise
    return pick["id"], pick_name(pick), got, why


def pick_name(r):
    return r.get("point", r["id"])


def release(point_id, item, qty):
    if point_id and qty:
        stock_t.update_item(Key={"id": point_id}, UpdateExpression="SET qty = qty + :q",
                            ExpressionAttributeValues={":q": int(qty)})


# ---------- routes ----------
def intake(body):
    text = (body.get("message") or "").strip()
    if not text:
        return resp(400, {"error": "message required"})
    try:
        p = parse_message(text)
    except Exception as e:  # model/JSON failure -> clean error, not a 500 trace
        return resp(502, {"error": "Could not parse message", "detail": str(e)})
    if not p.get("quantity") or p.get("item") not in ("blanket", "jacket"):
        return resp(422, {"error": "Need an item (blanket/jacket) and quantity", "parsed": p})
    pid, pname, got, why = reserve(p["item"], int(p["quantity"]))
    item = {
        "id": uuid.uuid4().hex[:8], "created": int(time.time()), "raw": text,
        "shelter": p.get("shelter") or "Unknown shelter", "item": p["item"],
        "quantity": int(p["quantity"]), "urgency": p.get("urgency") or "med",
        "deadline": p.get("deadline"), "status": "open", "volunteer": None,
        "source_id": pid, "source": pname, "allocated": got, "reason": why,
        "log": [f"Agent parsed message and matched {got}/{p['quantity']} from {pname}: {why}"],
    }
    requests_t.put_item(Item=item)
    return resp(201, item)


def claim(body):
    rid, vol = body.get("id"), (body.get("volunteer") or "").strip()
    if not rid or not vol:
        return resp(400, {"error": "id and volunteer required"})
    try:
        r = requests_t.update_item(
            Key={"id": rid},
            UpdateExpression="SET #s = :c, volunteer = :v, #l = list_append(#l, :e)",
            ConditionExpression="#s = :o",
            ExpressionAttributeNames={"#s": "status", "#l": "log"},
            ExpressionAttributeValues={":c": "claimed", ":o": "open", ":v": vol,
                                       ":e": [f"{vol} claimed this pickup"]},
            ReturnValues="ALL_NEW",
        )
        return resp(200, r["Attributes"])
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            cur = requests_t.get_item(Key={"id": rid}).get("Item", {})
            return resp(409, {"error": f"Already claimed by {cur.get('volunteer', 'someone else')}"})
        raise


def cancel(body):
    rid = body.get("id")
    r = requests_t.get_item(Key={"id": rid}).get("Item")
    if not r or r["status"] != "claimed":
        return resp(409, {"error": "Only a claimed pickup can be cancelled"})
    old_vol, old_src = r["volunteer"], r.get("source_id")
    release(old_src, r["item"], r.get("allocated", 0))
    pid, pname, got, why = reserve(r["item"], int(r["quantity"]), exclude=old_src)
    note = (f"{old_vol} dropped out. Agent re-planned: {got}/{r['quantity']} now from {pname}. {why}")
    try:
        out = requests_t.update_item(
            Key={"id": rid},
            UpdateExpression=("SET #s = :o, volunteer = :n, source_id = :si, #src = :sn, "
                              "allocated = :a, reason = :w, #l = list_append(#l, :e)"),
            ConditionExpression="#s = :c AND volunteer = :ov",
            ExpressionAttributeNames={"#s": "status", "#src": "source", "#l": "log"},
            ExpressionAttributeValues={":o": "open", ":c": "claimed", ":ov": old_vol, ":n": None,
                                       ":si": pid, ":sn": pname, ":a": got, ":w": why, ":e": [note]},
            ReturnValues="ALL_NEW",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            release(pid, r["item"], got)  # undo our new reservation
            return resp(409, {"error": "Request changed, refresh and retry"})
        raise
    return resp(200, out["Attributes"])


def list_requests():
    items = requests_t.scan()["Items"]
    order = {"high": 0, "med": 1, "low": 2}
    items.sort(key=lambda r: (order.get(r.get("urgency"), 1), -int(r["created"])))
    return resp(200, items)


def seed():
    for sid, point, item, qty in [
        ("s1", "Kukatpally Hub", "blanket", 60), ("s2", "Secunderabad Hub", "blanket", 25),
        ("s3", "Ameerpet Hub", "blanket", 90), ("s4", "Kukatpally Hub", "jacket", 30),
        ("s5", "Ameerpet Hub", "jacket", 15),
    ]:
        stock_t.put_item(Item={"id": sid, "point": point, "item": item, "qty": qty})
    return resp(200, {"seeded": True})


def handler(event, _ctx):
    path = event.get("rawPath", "")
    method = event.get("requestContext", {}).get("http", {}).get("method", "")
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return resp(400, {"error": "invalid JSON"})
    routes = {("POST", "/intake"): lambda: intake(body), ("POST", "/claim"): lambda: claim(body),
              ("POST", "/cancel"): lambda: cancel(body), ("GET", "/requests"): list_requests,
              ("GET", "/stock"): lambda: resp(200, stock_t.scan()["Items"]),
              ("POST", "/seed"): seed}
    fn = routes.get((method, path))
    return fn() if fn else resp(404, {"error": "not found"})
