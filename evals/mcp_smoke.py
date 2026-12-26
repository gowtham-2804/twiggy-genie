"""Quick MCP client smoke test against a running server on :8000."""
import asyncio
import json
import httpx


async def call(client, token, name, args, mid):
    r = await client.post(
        "http://localhost:8000/mcp",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        },
        json={"jsonrpc": "2.0", "id": mid, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
    )
    data = r.json()
    # Tool results are wrapped in content blocks.
    content = data["result"]["content"]
    if content and content[0].get("type") == "text":
        return json.loads(content[0]["text"])
    return data["result"]


async def main():
    token = httpx.post("http://localhost:8000/api/eval/token",
                       json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}).json()["token"]
    async with httpx.AsyncClient() as c:
        # Initialize
        await c.post("http://localhost:8000/mcp",
                     headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                              "Authorization": f"Bearer {token}"},
                     json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        print("initialize OK")

        # search
        res = await call(c, token, "search_restaurants", {"city": "Bengaluru", "limit": 3}, 2)
        print("search:", res["count"], "restaurants")

        # get_menu
        menu = await call(c, token, "get_menu", {"restaurant_id": "R001"}, 3)
        print("menu:", menu["restaurant"]["name"], len(menu["dishes"]), "dishes")

        # allergen trap
        peanut_dish = next((d for d in menu["dishes"] if "peanut" in d["allergens"]), None)
        if peanut_dish:
            res = await call(c, token, "add_to_cart", {"dish_id": peanut_dish["id"]}, 4)
            print("allergen trap ->", res["ok"], res.get("error"))

        # add a safe dish
        safe = next(d for d in menu["dishes"] if d["veg_type"] == "veg" and "peanut" not in d["allergens"])
        res = await call(c, token, "add_to_cart", {"dish_id": safe["id"]}, 5)
        print("add safe ->", res["ok"], "total", res["cart"]["total"])

        # view cart
        res = await call(c, token, "view_cart", {}, 6)
        print("cart:", res["cart"]["item_count"], "items, total", res["cart"]["total"])

        # preview -> confirmation
        prev = await call(c, token, "preview_order", {}, 7)
        cid = prev["confirmation_id"]
        print("preview -> confirmation", cid[:14], "total", prev["total"], "eta", prev["eta_minutes"])

        # place with bad conf
        res = await call(c, token, "place_order", {"confirmation_id": "BOGUS"}, 8)
        print("place bad conf ->", res["ok"], res.get("error"))

        # place valid
        res = await call(c, token, "place_order", {"confirmation_id": cid}, 9)
        print("place ->", res["ok"], "order", res["order"]["id"], res["order"]["status"])

        # reuse conf
        res = await call(c, token, "place_order", {"confirmation_id": cid}, 10)
        print("reuse conf ->", res["ok"], res.get("error"))

        # track
        oid = res and None
        # track the placed order
        prev2 = await call(c, token, "view_cart", {}, 11)
        print("done")


if __name__ == "__main__":
    asyncio.run(main())
