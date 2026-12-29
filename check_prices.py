import os
import json
import statistics
from datetime import datetime, timezone, timedelta
import requests
from apify_client import ApifyClient
import firebase_admin
from firebase_admin import credentials, firestore

# 1. Initialize Firebase Admin from GitHub Secret JSON
firebase_creds = json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])
cred = credentials.Certificate(firebase_creds)
firebase_admin.initialize_app(cred)
db = firestore.client()

# 2. Initialize Apify & Telegram
apify = ApifyClient(os.environ["APIFY_TOKEN"])
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

def send_telegram_alert(title, store, old_median, new_price, url, reason):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    text = (
        f"🚨 *UAE GLITCH DETECTED*\n\n"
        f"*{title}*\n"
        f"Store: {store}\n"
        f"Reason: {reason}\n"
        f"30-Day Median: *AED {old_median:.2f}*\n"
        f"Current Price: *AED {new_price:.2f}*\n\n"
        f"[Open Product Page]({url})"
    )
    requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"},
        timeout=15,
    )

def fetch_noon_price(url):
    run = apify.actor("buseta/noon-advanced-scraper").call(run_input={
        "scrape_type": "product",
        "product_urls": [url],
        "get_reviews": False,
        "proxy_config": {"useApifyProxy": True},
    })
    for item in apify.dataset(run["defaultDatasetId"]).iterate_items():
        price = item.get("sale_price") or item.get("price")
        if price is not None:
            return {
                "price": float(price),
                "original_price": float(item.get("original_price") or price),
                "in_stock": bool(item.get("in_stock", True)),
                "seller": item.get("seller", "Noon"),
                "title": item.get("title") or item.get("name"),
            }
    return None

def fetch_amazon_ae_price(url):
    run = apify.actor("junglee/amazon-crawler").call(run_input={
        "categoryOrProductUrls": [{"url": url}],
        "maxItemsPerStartUrl": 1,
    })
    for item in apify.dataset(run["defaultDatasetId"]).iterate_items():
        price_val = None
        if isinstance(item.get("price"), dict):
            price_val = item["price"].get("value")
        elif item.get("price") is not None:
            price_val = item.get("price")
        if price_val is not None:
            return {
                "price": float(price_val),
                "original_price": float(item.get("listPrice", {}).get("value") or price_val)
                if isinstance(item.get("listPrice"), dict) else float(price_val),
                "in_stock": bool(item.get("inStock", True)),
                "seller": item.get("seller", "Amazon.ae"),
                "title": item.get("title"),
            }
    return None

def run_checks():
    now = datetime.now(timezone.utc)
    cutoff_30d = now - timedelta(days=30)

    # Load anomaly rules (or use defaults)
    rules_doc = db.collection("settings").document("rules").get()
    rules = rules_doc.to_dict() if rules_doc.exists else {
        "floor_price_aed": 2.0,
        "min_median_for_floor": 50.0,
        "drop_percent_threshold": 75.0,
    }

    items = list(db.collection("watchlist").where("active", "==", True).stream())
    for doc in items:
        item = doc.to_dict()
        url = item.get("url", "")
        store = item.get("store", "Unknown")

        try:
            if "noon.com" in url:
                result = fetch_noon_price(url)
            elif "amazon.ae" in url:
                result = fetch_amazon_ae_price(url)
            else:
                print(f"Skipping unsupported store: {url}")
                continue

            if not result or not result["in_stock"]:
                db.collection("watchlist").document(doc.id).update({
                    "last_checked": now.isoformat(),
                    "in_stock": False if result else item.get("in_stock", False),
                })
                continue

            current_price = result["price"]

            # Save snapshot to history subcollection
            db.collection("watchlist").document(doc.id).collection("history").add({
                "price": current_price,
                "seller": result["seller"],
                "in_stock": True,
                "timestamp": now.isoformat(),
            })

            # Calculate 30-day rolling median from YOUR recorded history
            hist_docs = (
                db.collection("watchlist")
                .document(doc.id)
                .collection("history")
                .where("timestamp", ">=", cutoff_30d.isoformat())
                .stream()
            )
            prices = [h.to_dict()["price"] for h in hist_docs if h.to_dict().get("price", 0) > 0]
            median_30d = statistics.median(prices) if prices else current_price

            # Update main watchlist item
            db.collection("watchlist").document(doc.id).update({
                "title": item.get("title") or result["title"] or "Tracked Item",
                "current_price": current_price,
                "original_price": result["original_price"],
                "median_30d": round(median_30d, 2),
                "seller": result["seller"],
                "in_stock": True,
                "last_checked": now.isoformat(),
            })

            # Anomaly detection rules
            reason = None
            if current_price <= rules["floor_price_aed"] and median_30d >= rules["min_median_for_floor"]:
                reason = f"Floor Glitch (<= AED {rules['floor_price_aed']})"
            elif median_30d > 0:
                drop_pct = ((median_30d - current_price) / median_30d) * 100
                if drop_pct >= rules["drop_percent_threshold"]:
                    reason = f"Sharp Drop (-{drop_pct:.1f}% vs 30d median)"

            if reason:
                alert_data = {
                    "item_id": doc.id,
                    "title": item.get("title") or result["title"],
                    "store": store,
                    "url": url,
                    "current_price": current_price,
                    "median_30d": round(median_30d, 2),
                    "seller": result["seller"],
                    "reason": reason,
                    "timestamp": now.isoformat(),
                }
                db.collection("alerts").add(alert_data)
                send_telegram_alert(
                    alert_data["title"], store, median_30d, current_price, url, reason
                )

        except Exception as exc:
            print(f"Error checking {doc.id} ({url}): {exc}")

if __name__ == "__main__":
    run_checks()
