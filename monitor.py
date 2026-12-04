import os
import json
import re
import requests
import hashlib
import base64
import time
from urllib.parse import urlparse
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, ed25519
from datetime import datetime, timezone, date

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
CONGRESS_API_KEY = os.environ.get("CONGRESS_API_KEY", "").strip()
KALSHI_API_KEY = os.environ.get("KALSHI_API_KEY", "").strip()
KALSHI_PRIVATE_KEY = os.environ.get("KALSHI_PRIVATE_KEY", "").replace("\\n", "\n").strip()
_KALSHI_PRIVATE_KEY_OBJECT = None

CONGRESS_BASE = "https://api.congress.gov/v3"
BILLS = {
    "H.R. 4393": f"{CONGRESS_BASE}/bill/119/hr/4393",
    "H.Res. 1560": f"{CONGRESS_BASE}/bill/119/hres/1560",
}
POLY_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
DEADLINE = date(2027, 1, 3)
HEADERS = {"User-Agent": "DignityActMonitor/4.0", "Accept": "application/json"}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def kalshi_auth_headers(method, url):
    """Assina requests Kalshi com Ed25519 ou RSA-PSS, conforme a chave cadastrada."""
    global _KALSHI_PRIVATE_KEY_OBJECT
    if not KALSHI_API_KEY and not KALSHI_PRIVATE_KEY:
        return {}
    if not KALSHI_API_KEY or not KALSHI_PRIVATE_KEY:
        raise RuntimeError("Credenciais Kalshi incompletas: configure KALSHI_API_KEY e KALSHI_PRIVATE_KEY.")

    if _KALSHI_PRIVATE_KEY_OBJECT is None:
        try:
            _KALSHI_PRIVATE_KEY_OBJECT = serialization.load_pem_private_key(
                KALSHI_PRIVATE_KEY.encode("utf-8"),
                password=None,
            )
        except Exception as exc:
            raise RuntimeError("KALSHI_PRIVATE_KEY inválida ou em formato PEM não reconhecido.") from exc

    timestamp = str(int(time.time() * 1000))
    path = urlparse(url).path.split("?")[0]
    message = (timestamp + method.upper() + path).encode("utf-8")
    private_key = _KALSHI_PRIVATE_KEY_OBJECT

    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        signature = private_key.sign(message)
    else:
        signature = private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=hashes.SHA256().digest_size,
            ),
            hashes.SHA256(),
        )

    return {
        "KALSHI-ACCESS-KEY": KALSHI_API_KEY,
        "KALSHI-ACCESS-TIMESTAMP": timestamp,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii"),
    }


def get_json(url, params=None):
    headers = {}
    if url.startswith(KALSHI_BASE):
        headers = kalshi_auth_headers("GET", url)
    response = SESSION.get(url, params=params, headers=headers, timeout=25)
    response.raise_for_status()
    return response.json()


def congress_get(path, extra=None):
    params = {"api_key": CONGRESS_API_KEY, "format": "json"}
    if extra:
        params.update(extra)
    return get_json(path, params)


def get_bill_data(label, url):
    payload = congress_get(url)
    bill = payload.get("bill", {})
    if not bill:
        raise ValueError(f"Resposta sem dados para {label}")
    latest = bill.get("latestAction") or {}
    cosponsors = bill.get("cosponsors") or {}
    sponsors = bill.get("sponsors") or []
    lead_sponsor = ""
    if sponsors:
        lead_sponsor = " ".join(
            part for part in (
                sponsors[0].get("firstName", ""),
                sponsors[0].get("lastName", "")
            ) if part
        ).strip()
    return {
        "label": label,
        "title": bill.get("title", label),
        "introduced_date": bill.get("introducedDate", ""),
        "latest_date": latest.get("actionDate", ""),
        "latest_text": latest.get("text", "Ação mais recente não informada."),
        "cosponsor_count": cosponsors.get("count"),
        "lead_sponsor": lead_sponsor,
        "url": bill.get("url") or "",
        "error": None,
    }


def get_legislation():
    if not CONGRESS_API_KEY:
        raise RuntimeError("CONGRESS_API_KEY não está disponível no ambiente.")
    result, errors = {}, []
    for label, url in BILLS.items():
        try:
            item = get_bill_data(label, url)
            try:
                data = congress_get(url + "/actions", {"limit": 250, "sort": "ASC"})
                container = data.get("actions", {})
                actions = container.get("actions", []) if isinstance(container, dict) else container
                item["actions"] = [
                    {"date": a.get("actionDate", ""), "text": a.get("text", "")}
                    for a in actions if isinstance(a, dict) and a.get("text")
                ]
            except Exception as exc:
                item["actions"] = []
                item["actions_error"] = str(exc)[:100]
            result[label] = item
        except Exception as exc:
            errors.append(f"{label}: {str(exc)[:130]}")
            result[label] = {"label": label, "error": str(exc)[:160], "actions": []}
    if all(item.get("error") for item in result.values()):
        raise RuntimeError(" | ".join(errors))
    return result, errors


def walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from walk_dicts(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk_dicts(value)


def is_dignity_market(title):
    # Match only the actual bill/act in the market title, never a loose description match.
    text = re.sub(r"[^a-z0-9. ]+", " ", str(title).lower())
    patterns = (
        r"\bdignity act\b",
        r"\bdignidad act\b",
        r"\bh\.?r\.?\s*4393\b",
        r"\bhr\s*4393\b",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def parse_poly_yes(market):
    try:
        outcomes = market.get("outcomes", [])
        prices = market.get("outcomePrices", [])
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(prices, str):
            prices = json.loads(prices)
        for index, outcome in enumerate(outcomes):
            if str(outcome).strip().lower() == "yes" and index < len(prices):
                value = float(prices[index])
                if 0 <= value <= 1:
                    return round(value * 100, 1)
    except (ValueError, TypeError, IndexError, json.JSONDecodeError):
        pass
    return None


def classify_market(title):
    text = str(title).lower()
    if any(term in text for term in (
        "become law", "signed into law", "enacted", "become a law",
        "signed by the president", "becomes law", "granted legal status",
        "grant legal status", "undocumented immigrants be granted"
    )):
        return "law"
    if any(term in text for term in (
        "floor vote", "vote on", "voted on", "house vote", "put to a vote",
        "receive a vote", "considered by the house", "pass the house",
        "pass hr 4393", "pass h.r. 4393"
    )):
        return "vote"
    return None


def is_related_immigration_market(title):
    text = re.sub(r"[^a-z0-9. ]+", " ", str(title).lower())
    return (
        "undocumented immigrants" in text and ("legal status" in text or "granted" in text)
    ) or (
        "dreamers" in text and ("legal status" in text or "granted" in text)
    ) or (
        "work permits" in text and ("undocumented" in text or "immigrants" in text)
    ) or (
        "dreamer bill" in text and ("house" in text or "pass" in text or "vote" in text)
    )


def walk_markets_with_context(obj, context=""):
    if isinstance(obj, dict):
        own = " ".join(str(obj.get(k) or "") for k in (
            "question", "title", "name", "description", "eventTitle"
        ))
        combined = (context + " " + own).strip()
        # Search results often put the event title on a parent object and the
        # actual tradable markets below it. Preserve that context.
        if any(k in obj for k in ("outcomes", "outcomePrices", "clobTokenIds")):
            yield obj, combined
        for value in obj.values():
            if isinstance(value, (dict, list)):
                yield from walk_markets_with_context(value, combined)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk_markets_with_context(value, context)


def get_polymarket():
    result = {"vote": [], "law": [], "related": [], "errors": []}
    seen = set()
    for query in ("Dignity Act", "DIGNIDAD Act", "H.R. 4393"):
        try:
            payload = get_json(POLY_SEARCH_URL, {"q": query})
            for market, context in walk_markets_with_context(payload):
                title = str(market.get("question") or market.get("title") or "").strip()
                searchable = (context + " " + title).strip()
                if not title:
                    continue
                exact = is_dignity_market(title)
                category = classify_market(searchable)
                probability = parse_poly_yes(market)
                if probability is not None and exact:
                    bucket = category if category else "law"
                    key = str(market.get("id") or market.get("conditionId") or title)
                    if key not in seen:
                        seen.add(key)
                        result[bucket].append({
                            "question": title,
                            "probability": probability,
                            "url": market.get("url") or market.get("slug") or "",
                        })
        except Exception as exc:
            result["errors"].append(str(exc)[:100])
    return result


def kalshi_probability(market):
    def number(key):
        try:
            value = float(market.get(key))
            return value if 0 <= value <= 1 else None
        except (TypeError, ValueError):
            return None

    bid = number("yes_bid_dollars")
    ask = number("yes_ask_dollars")
    last = number("last_price_dollars")
    if bid is not None and ask is not None and ask >= bid:
        return round(((bid + ask) / 2) * 100, 1), "meio do spread"
    if last is not None:
        return round(last * 100, 1), "último negócio"
    return None, None


def get_kalshi():
    result = {"vote": [], "law": [], "related": [], "errors": []}
    seen = set()

    def add_market(market, event_title="", event_url=""):
        # Kalshi frequentemente coloca o nome curto do projeto em subtitle,
        # enquanto title contém a pergunta completa do contrato.
        short_title = str(market.get("subtitle") or market.get("yes_sub_title") or "").strip()
        full_title = str(market.get("title") or "").strip()
        title = short_title or full_title
        searchable = " ".join((event_title, full_title, short_title)).strip()
        if not title:
            return
        exact = is_dignity_market(searchable)
        category = classify_market(searchable)
        probability, basis = kalshi_probability(market)
        if probability is None:
            return
        if exact:
            bucket = category if category in ("vote", "law") else "law"
        else:
            return
        key = str(market.get("ticker") or title)
        if key in seen:
            return
        seen.add(key)
        result[bucket].append({
            "question": title,
            "probability": probability,
            "basis": basis,
            "ticker": market.get("ticker", ""),
            "url": event_url or ("https://kalshi.com/markets/" + str(market.get("ticker", "")).lower()),
        })

    # O Dignity Act está listado dentro da série "Which bills will become law in 2026"
    # (KXBILLS). Buscar a série evita depender da primeira página global de mercados.
    try:
        payload = get_json(KALSHI_BASE + "/events", {
            "series_ticker": "KXBILLS",
            "with_nested_markets": "true",
            "limit": 200,
        })
        events = payload.get("events", [])
        for event in events:
            event_title = str(event.get("title") or event.get("sub_title") or "")
            nested = event.get("markets") or []
            for market in nested:
                add_market(market, event_title, event.get("url", ""))
        # Fallback: consulta paginada de mercados da mesma série, se a resposta
        # de eventos não trouxer contratos aninhados.
        if not result["vote"] and not result["law"]:
            payload = get_json(KALSHI_BASE + "/markets", {
                "series_ticker": "KXBILLS",
                "limit": 200,
                "status": "open",
            })
            for market in payload.get("markets", []):
                title = str(market.get("title") or market.get("subtitle") or "")
                if is_dignity_market(title):
                    add_market(market)
    except Exception as exc:
        result["errors"].append("série KXBILLS: " + str(exc)[:100])
    return result


def latest_line(item):
    if not item or item.get("error"):
        return "indisponível: " + (item or {}).get("error", "sem dados")
    return f'{item.get("latest_date", "")} — {item.get("latest_text", "")}'.strip(" —")


def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    response = requests.post(url, data={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True,
    }, timeout=25)
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram não confirmou o envio.")


def market_line(items, errors):
    if items:
        return " | ".join(
            f'{item["probability"]:.1f}% ({item["question"][:85]})'
            for item in items[:2]
        )
    if errors:
        return "consulta indisponível"
    return "sem mercado específico localizado"



def load_state():
    try:
        with open(".state/state.json", "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}

def save_state(state):
    os.makedirs(".state", exist_ok=True)
    tmp = ".state/state.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, ".state/state.json")

def get_related_events():
    found, errors = [], []
    since = (datetime.now(timezone.utc) - __import__("datetime").timedelta(days=90)).strftime("%Y-%m-%dT00:00:00Z")
    for endpoint, label in (("/committee-meeting/119/house", "Reunião de comissão"), ("/hearing/119/house", "Audiência")):
        try:
            payload = congress_get(CONGRESS_BASE + endpoint, {"fromDateTime": since, "limit": 250})
            candidates = []
            for value in payload.values():
                if isinstance(value, list):
                    candidates.extend(value)
            for item in candidates:
                blob = json.dumps(item, ensure_ascii=False)
                if related_event_match(blob):
                    found.append({"type": label, "date": item.get("date") or item.get("updateDate") or "",
                                  "title": item.get("title") or item.get("name") or label})
        except Exception as exc:
            errors.append(label + ": " + str(exc)[:90])
    return found[:6], errors

def related_event_match(value):
    t = re.sub(r"[^a-z0-9. ]", " ", str(value).lower())
    return bool(re.search(r"\bh\.?r\.?\s*4393\b|\bhres\.?\s*1560\b|\bdignity act\b|\bdignidad act\b", t))

def compact_market_line(platform, data):
    exact = data.get("vote", []) + data.get("law", [])
    if exact:
        # Mostrar somente percentuais de contratos diretamente ligados ao Dignity Act/H.R. 4393.
        return platform + ": " + " | ".join(
            f'{item["probability"]:.1f}%'
            for item in exact[:2]
        )
    if data.get("errors"):
        return platform + ": consulta indisponível"
    return platform + ": não listado — sem contrato próprio disponível"



def congress_line(legislation, errors):
    if not legislation:
        return "Congress.gov API: indisponível"
    parts = []
    for label in ("H.R. 4393", "H.Res. 1560"):
        item = legislation.get(label, {})
        if item.get("error"):
            continue
        date_text = item.get("latest_date") or "data não informada"
        action = item.get("latest_text") or "ação não informada"
        parts.append(f"{label} — {date_text}: {action}")
    if not parts:
        return "Congress.gov API: indisponível"
    return "Congress.gov API: " + " | ".join(parts)



def main():
    now = datetime.now(timezone.utc)
    previous = load_state()
    current_hour = now.strftime("%Y-%m-%dT%H")
    if previous.get("last_sent_hour") == current_hour:
        print("Relatório já enviado nesta hora UTC; envio duplicado evitado.")
        return

    try:
        legislation, congress_errors = get_legislation()
    except Exception as exc:
        legislation, congress_errors = {}, [str(exc)[:150]]

    poly = get_polymarket()
    kalshi = get_kalshi()

    lines = [
        compact_market_line("Kalshi", kalshi),
        compact_market_line("Polymarket", poly),
        congress_line(legislation, congress_errors),
    ]

    latest = {
        label: f'{item.get("latest_date", "")} — {item.get("latest_text", "")}'.strip(" —")
        for label, item in legislation.items()
    }
    hr = legislation.get("H.R. 4393", {})
    cosponsors = hr.get("cosponsor_count")
    fingerprint = json.dumps({"latest": latest, "cosponsors": cosponsors}, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(fingerprint.encode()).hexdigest()

    send_telegram("\n".join(lines))
    save_state({
        "digest": digest,
        "latest": latest,
        "cosponsors": cosponsors,
        "updated": now.isoformat(),
        "last_sent_hour": current_hour,
    })
    print("Relatório de três linhas enviado; histórico atualizado.")

if __name__ == "__main__":
    main()
