import os
import json
import requests
from datetime import datetime, timezone, date

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
CONGRESS_API_KEY = os.environ.get("CONGRESS_API_KEY", "").strip()

BASE = "https://api.congress.gov/v3"
BILLS = {
    "H.R. 4393": f"{BASE}/bill/119/hr/4393",
    "H.Res. 1560": f"{BASE}/bill/119/hres/1560",
}
POLY_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
DEADLINE = date(2027, 1, 3)
HEADERS = {"User-Agent": "DignityActMonitor/3.0", "Accept": "application/json"}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

def get_json(url, params=None):
    r = SESSION.get(url, params=params, timeout=25)
    r.raise_for_status()
    return r.json()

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
    return {
        "label": label,
        "title": bill.get("title", label),
        "latest_date": latest.get("actionDate", ""),
        "latest_text": latest.get("text", "Ação mais recente não informada."),
        "cosponsor_count": cosponsors.get("count"),
        "url": bill.get("url") or "",
        "error": None,
    }

def get_legislation():
    if not CONGRESS_API_KEY:
        raise RuntimeError("CONGRESS_API_KEY não está disponível no ambiente.")
    result = {}
    errors = []
    for label, url in BILLS.items():
        try:
            item = get_bill_data(label, url)
            actions_url = url + "/actions"
            try:
                data = congress_get(actions_url, {"limit": 250, "sort": "ASC"})
                container = data.get("actions", {})
                actions = container.get("actions", []) if isinstance(container, dict) else container
                item["actions"] = [
                    {"date": a.get(" actionDate") or a.get("actionDate", ""),
                     "text": a.get("text", "")}
                    for a in actions if isinstance(a, dict) and a.get("text")
                ]
            except Exception as e:
                item["actions"] = []
                item["actions_error"] = str(e)[:100]
            result[label] = item
        except Exception as e:
            errors.append(f"{label}: {str(e)[:130]}")
            result[label] = {"label": label, "error": str(e)[:160], "actions": []}
    if all(v.get("error") for v in result.values()):
        raise RuntimeError(" | ".join(errors))
    return result, errors

def walk_markets(obj):
    if isinstance(obj, dict):
        if ("outcomePrices" in obj and ("question" in obj or "title" in obj)):
            yield obj
        for value in obj.values():
            yield from walk_markets(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk_markets(value)

def parse_yes(market):
    try:
        outcomes = market.get("outcomes", [])
        prices = market.get("outcomePrices", [])
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(prices, str):
            prices = json.loads(prices)
        for i, name in enumerate(outcomes):
            if str(name).strip().lower() == "yes":
                return round(float(prices[i]) * 100, 1)
    except Exception:
        return None
    return None

def get_polymarket():
    result = {"vote": [], "law": [], "errors": []}
    seen = set()
    for query in ("Dignity Act", "DIGNIDAD Act", "H.R. 4393"):
        try:
            data = get_json(POLY_SEARCH_URL, {"q": query})
            for m in walk_markets(data):
                question = str(m.get("question") or m.get("title") or "").strip()
                desc = str(m.get("description") or "")
                searchable = (question + " " + desc).lower()
                key = str(m.get("id") or question)
                if key in seen:
                    continue
                seen.add(key)
                prob = parse_yes(m)
                if prob is None:
                    continue
                item = {"question": question, "probability": prob}
                if any(x in searchable for x in (
                    "become law", "signed into law", "enacted", "become a law",
                    "signed by the president"
                )):
                    result["law"].append(item)
                elif any(x in searchable for x in (
                    "floor vote", "vote on", "voted on", "house vote",
                    "put to a vote", "receive a vote", "considered by the house"
                )):
                    result["vote"].append(item)
        except Exception as e:
            result["errors"].append(str(e)[:100])
    return result

def estimate(legislation, days_left):
    hr = legislation.get("H.R. 4393", {})
    rule = legislation.get("H.Res. 1560", {})
    if hr.get("error"):
        return None, None, "Estimativa suspensa: não foi possível validar H.R. 4393."
    hr_text = (hr.get("latest_text") or "").lower()
    rule_text = (rule.get("latest_text") or "").lower()
    actions = " ".join(a.get("text", "") for a in rule.get("actions", [])).lower()
    # Explicit milestones, not stale mentions in the historical action text.
    if "became public law" in hr_text or "became public law" in " ".join(a.get("text","").lower() for a in hr.get("actions", [])):
        return 100.0, 100.0, "O registro oficial indica promulgação."
    if "passed the house" in hr_text or "passed the house" in " ".join(a.get("text","").lower() for a in hr.get("actions", [])):
        return 100.0, 20.0, "H.R. 4393 aprovado na Câmara; restam etapas legislativas."
    rule_advanced = any(s in rule_text for s in ("reported", "placed on the calendar", "motion to consider"))
    rule_adopted = any(s in rule_text for s in ("agreed to", "resolution agreed to"))
    if rule_adopted:
        vote, law, why = 95.0, 30.0, "A Câmara adotou a regra para consideração do projeto."
    elif rule_advanced:
        vote, law, why = 65.0, 18.0, "A resolução de procedimento avançou oficialmente."
    elif rule.get("latest_text"):
        vote, law, why = 12.0, 2.0, "H.Res. 1560 foi apresentada e encaminhada à Comissão de Regras; ainda não foi adotada."
    else:
        vote, law, why = 4.0, 0.5, "Sem evidência oficial de encaminhamento para votação."
    if days_left <= 14 and vote < 90:
        vote *= 0.55
        law *= 0.55
    elif days_left <= 31 and vote < 90:
        vote *= 0.8
        law *= 0.8
    return round(vote, 1), round(law, 1), why

def latest_line(item):
    if not item or item.get("error"):
        return "indisponível: " + (item or {}).get("error", "sem dados")
    return f'{item.get("latest_date","")} — {item.get("latest_text","")}'.strip(" —")

def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    r = requests.post(url, data={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": True
    }, timeout=25)
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram não confirmou o envio.")

def market_line(items, errors):
    if items:
        return " | ".join(f'{x["probability"]:.1f}% ({x["question"][:90]})' for x in items[:2])
    if errors:
        return "consulta indisponível"
    return "nenhum mercado equivalente localizado"

def main():
    now = datetime.now(timezone.utc)
    days_left = (DEADLINE - now.date()).days
    try:
        legislation, errors = get_legislation()
    except Exception as e:
        legislation, errors = {}, [str(e)[:180]]
    markets = get_polymarket()
    vote, law, reason = estimate(legislation, days_left) if legislation else (None, None, "Estimativa suspensa: consulta oficial indisponível.")
    vote_s = "indisponível" if vote is None else f"{vote:.1f}%"
    law_s = "indisponível" if law is None else f"{law:.1f}%"
    hr = legislation.get("H.R. 4393", {})
    rule = legislation.get("H.Res. 1560", {})
    cosponsors = hr.get("cosponsor_count")
    cosponsor_s = str(cosponsors) if cosponsors is not None else "não informado pela API"
    errors = errors + markets["errors"]
    lines = [
        "DIGNITY ACT MONITOR",
        f'{now.strftime("%d/%m/%Y %H:%M UTC")} | Prazo: 03/01/2027 ({days_left} dias)',
        "",
        f"Votação em plenário: {vote_s}",
        "Polymarket: " + market_line(markets["vote"], markets["errors"]),
        "",
        f"Virar lei: {law_s}",
        "Polymarket: " + market_line(markets["law"], markets["errors"]),
        "",
        "MOVIMENTAÇÃO OFICIAL",
        "H.R. 4393: " + latest_line(hr),
        "H.Res. 1560 (regra para levar H.R. 4393 ao plenário): " + latest_line(rule),
        f"Copatrocinadores de H.R. 4393: {cosponsor_s}",
        "",
        "LEITURA: " + reason,
        "Kalshi: não integrada.",
        "Probabilidades próprias são estimativas heurísticas, não previsões estatísticas calibradas."
    ]
    if errors:
        lines += ["", "AVISO: " + " | ".join(errors[:2])]
    send_telegram("\n".join(lines))
    print("Relatório enviado; Congress.gov e Telegram concluídos.")

if __name__ == "__main__":
    main()
