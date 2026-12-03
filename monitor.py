import os
import json
import requests
from datetime import datetime, timezone, date

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
CONGRESS_API_KEY = os.environ.get("CONGRESS_API_KEY", "").strip()

CONGRESS_BILL_URL = "https://api.congress.gov/v3/bill/119/hr/4393"
CONGRESS_ACTIONS_URL = CONGRESS_BILL_URL + "/actions"
POLY_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
DEADLINE = date(2027, 1, 3)
HEADERS = {"User-Agent": "DignityActMonitor/2.0"}

def get_json(url, params=None):
    response = requests.get(url, params=params, headers=HEADERS, timeout=25)
    response.raise_for_status()
    return response.json()

def collect_markets(obj):
    found = []
    if isinstance(obj, dict):
        if "outcomePrices" in obj and ("question" in obj or "title" in obj):
            found.append(obj)
        for value in obj.values():
            found.extend(collect_markets(value))
    elif isinstance(obj, list):
        for value in obj:
            found.extend(collect_markets(value))
    return found

def yes_probability(market):
    try:
        outcomes = market.get("outcomes", [])
        prices = market.get("outcomePrices", [])
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(prices, str):
            prices = json.loads(prices)
        for index, outcome in enumerate(outcomes):
            if str(outcome).strip().lower() == "yes":
                return float(prices[index]) * 100
    except (ValueError, TypeError, IndexError, json.JSONDecodeError):
        pass
    return None

def get_polymarket():
    try:
        data = get_json(POLY_SEARCH_URL, {"q": "Dignity Act"})
        markets = collect_markets(data)
        result = {"vote": None, "law": None, "error": None}
        for market in markets:
            question = str(market.get("question") or market.get("title") or "")
            description = str(market.get("description") or "")
            searchable = (question + " " + description).lower()
            if "dignity act" not in searchable:
                continue
            probability = yes_probability(market)
            if probability is None:
                continue
            item = {"question": question, "probability": probability}
            if any(term in searchable for term in (
                "become law", "signed into law", "enacted",
                "signed by the president", "become a law"
            )):
                result["law"] = item
            elif any(term in searchable for term in (
                "floor vote", "vote on", "voted on", "house vote",
                "put to a vote", "receive a vote"
            )):
                result["vote"] = item
        return result
    except Exception as exc:
        return {"vote": None, "law": None, "error": str(exc)[:160]}

def get_legislation():
    if not CONGRESS_API_KEY:
        return {
            "title": "H.R. 4393", "latest_text": "", "latest_date": "",
            "all_actions": "", "url": "https://www.congress.gov/bill/119th-congress/house-bill/4393",
            "error": "CONGRESS_API_KEY ausente no ambiente do GitHub Actions."
        }
    params = {"api_key": CONGRESS_API_KEY, "format": "json"}
    try:
        payload = get_json(CONGRESS_BILL_URL, params)
        bill = payload.get("bill", {})
        if not bill:
            raise ValueError("A API respondeu, mas não retornou os dados de H.R. 4393.")
        latest = bill.get("latestAction") or {}
        latest_text = latest.get("text", "Ação mais recente não informada.")
        latest_date = latest.get("actionDate", "")
        action_texts = []
        try:
            actions_payload = get_json(
                CONGRESS_ACTIONS_URL,
                {**params, "limit": 250, "sort": "ASC"}
            )
            action_container = actions_payload.get("actions", {})
            if isinstance(action_container, dict):
                action_list = action_container.get("actions", [])
            elif isinstance(action_container, list):
                action_list = action_container
            else:
                action_list = []
            action_texts = [
                str(item.get("text", "")) for item in action_list
                if isinstance(item, dict) and item.get("text")
            ]
        except Exception:
            action_texts = []
        return {
            "title": bill.get("title", "H.R. 4393"),
            "latest_text": latest_text,
            "latest_date": latest_date,
            "all_actions": " ".join(action_texts).lower(),
            "url": bill.get("url", "https://www.congress.gov/bill/119th-congress/house-bill/4393"),
            "error": None
        }
    except Exception as exc:
        return {
            "title": "H.R. 4393", "latest_text": "", "latest_date": "",
            "all_actions": "", "url": "https://www.congress.gov/bill/119th-congress/house-bill/4393",
            "error": str(exc)[:180]
        }

def estimate_probabilities(legislation, days_left):
    if legislation["error"]:
        return None, None, "Estimativa suspensa: falha na validação legislativa oficial."
    latest = legislation["latest_text"].lower()
    history = legislation["all_actions"]
    combined = latest + " " + history
    if "became public law" in combined or "signed by president" in combined:
        return 100.0, 100.0, "O registro oficial indica que o projeto virou lei."
    if "passed the house" in combined or "passed house" in combined:
        vote, law = 100.0, 18.0
        reason = "Aprovado na Câmara; ainda depende das etapas restantes."
    elif any(term in latest for term in (
        "placed on the calendar", "scheduled for consideration",
        "providing for consideration"
    )):
        vote, law = 75.0, 22.0
        reason = "Há indicação oficial de encaminhamento para consideração em plenário."
    elif "ordered to be reported" in combined or "reported (amended)" in combined:
        vote, law = 22.0, 5.0
        reason = "Avanço registrado em comissão; sem votação em plenário confirmada."
    elif "discharge petition" in combined:
        vote, law = 15.0, 3.0
        reason = "Há registro de iniciativa para retirar o projeto da comissão."
    else:
        vote, law = 3.0, 0.5
        reason = "A última ação oficial não indica votação em plenário agendada."
    if days_left <= 14 and vote < 75:
        vote *= 0.65
        law *= 0.65
    elif days_left <= 31 and vote < 75:
        vote *= 0.85
        law *= 0.85
    return round(vote, 1), round(law, 1), reason

def market_text(market, error):
    if error:
        return "indisponível (falha na consulta)"
    if not market:
        return "sem mercado equivalente identificado"
    return f'{market["probability"]:.1f}%'

def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    response = requests.post(url, data={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True
    }, timeout=25)
    response.raise_for_status()

def main():
    now = datetime.now(timezone.utc)
    days_left = (DEADLINE - now.date()).days
    legislation = get_legislation()
    markets = get_polymarket()
    vote_est, law_est, assessment = estimate_probabilities(legislation, days_left)

    vote_text = "indisponível" if vote_est is None else f"{vote_est:.1f}%"
    law_text = "indisponível" if law_est is None else f"{law_est:.1f}%"
    latest = legislation["latest_text"] or (
        "Consulta falhou: " + legislation["error"]
    )
    if legislation["latest_date"]:
        latest = legislation["latest_date"] + " — " + latest

    poly_error = markets.get("error")
    report = (
        "DIGNITY ACT MONITOR\n"
        f"{now.strftime('%d/%m/%Y %H:%M UTC')} | Prazo: 03/01/2027 ({days_left} dias)\n\n"
        f"Votação em plenário: {vote_text}\n"
        f"Polymarket: {market_text(markets['vote'], poly_error)}\n\n"
        f"Virar lei: {law_text}\n"
        f"Polymarket: {market_text(markets['law'], poly_error)}\n\n"
        f"Última ação oficial — H.R. 4393:\n{latest}\n\n"
        f"Cenário: {assessment}\n"
        "Kalshi: não monitorada.\n\n"
        "Estimativas próprias são heurísticas, não odds de mercado."
    )
    send_telegram(report)
    print("Relatório enviado ao Telegram.")

if __name__ == "__main__":
    main()
