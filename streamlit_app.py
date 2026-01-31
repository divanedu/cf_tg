"""
Streamlit app that:
- collects Telegram /start subscribers
- sends hourly contract updates (Asia/Almaty)
- catches up for missed hours after sleep
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

# ================== USER SETTINGS ==================
TZ = ZoneInfo("Asia/Almaty")
MIN_SUM_MLN = 20
PAGE_SIZE = 500
DETAIL_BATCH = 50
SUBJECT_CHUNK_SIZE = 200

GRAPHQL_URL = "https://ows.goszakup.gov.kz/v3/graphql"
TOKEN = "711d774c72600d3a14b6df6ec7642533"
REQUEST_TIMEOUT = 60

STATE_PATH = "telegram_streamlit_state.json"
CSV_DIR = "./"
AUTO_RUN_ON_LOAD = True

HEADERS: Dict[str, str] = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {TOKEN}",
}

CONTRACTS_LIGHT_QUERY = """
query GetContractsLight($filter: ContractFiltersInput, $limit: Int, $after: Int) {
  Contract(filter: $filter, limit: $limit, after: $after) {
    id
    crdate
    ecEndDate
    contractNumber
    contractNumberSys
    contractSumWnds
    customerId
    customerBin
    supplierId
    supplierBiin
    descriptionRu
    refContractStatusId
    RefContractStatus { nameRu }
  }
}
"""

CONTRACTS_DETAILS_QUERY = """
query GetContractsDetails($filter: ContractFiltersInput, $limit: Int) {
  Contract(filter: $filter, limit: $limit) {
    id
    File { filePath }
    ContractUnits {
      Plans {
        refEnstruCode
        extraDescRu
        RefTradeMethods { nameRu }
        PlansKato {
          fullDeliveryPlaceNameRu
          RefKato { nameRu }
        }
      }
    }
  }
}
"""

SUBJECTS_QUERY = """
query GetSubjects($filter: SubjectFiltersInput, $limit: Int) {
  Subjects(filter: $filter, limit: $limit) {
    pid
    nameRu
    fullNameRu
    phone
    email
  }
}
"""


@dataclass
class State:
    chat_ids: Set[int]
    update_offset: Optional[int]
    last_sent_end_iso: Optional[str]


def load_state() -> State:
    if not os.path.exists(STATE_PATH):
        return State(chat_ids=set(), update_offset=None, last_sent_end_iso=None)
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        chat_ids = {int(x) for x in raw.get("chat_ids", [])}
        return State(
            chat_ids=chat_ids,
            update_offset=raw.get("update_offset"),
            last_sent_end_iso=raw.get("last_sent_end_iso"),
        )
    except Exception:
        return State(chat_ids=set(), update_offset=None, last_sent_end_iso=None)


def save_state(state: State) -> None:
    data = {
        "chat_ids": sorted(state.chat_ids),
        "update_offset": state.update_offset,
        "last_sent_end_iso": state.last_sent_end_iso,
    }
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_bot_token() -> str:
    # Streamlit secrets first, then env var
    if "TG_BOT_TOKEN" in st.secrets:
        return str(st.secrets["TG_BOT_TOKEN"]).strip()
    return os.getenv("TG_BOT_TOKEN", "").strip()


def api_get(token: str, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    r = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return r.json()


def api_post(token: str, method: str, data: Optional[Dict[str, Any]] = None, files: Any = None) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    r = requests.post(url, data=data, files=files, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return r.json()


def send_document(token: str, chat_id: int, file_path: str) -> None:
    with open(file_path, "rb") as f:
        files = {"document": f}
        data = {"chat_id": chat_id}
        api_post(token, "sendDocument", data=data, files=files)


def send_message(token: str, chat_id: int, text: str) -> None:
    api_post(token, "sendMessage", data={"chat_id": chat_id, "text": text})


def fetch_updates(token: str, state: State) -> State:
    # Fetch all pending updates (short polling) to capture /start messages
    offset = state.update_offset
    while True:
        params: Dict[str, Any] = {"timeout": 0, "limit": 100}
        if offset is not None:
            params["offset"] = offset
        data = api_get(token, "getUpdates", params)
        updates = data.get("result", []) if data.get("ok") else []
        if not updates:
            break
        for upd in updates:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            if chat_id:
                state.chat_ids.add(int(chat_id))
    state.update_offset = offset
    return state


def gql(session: requests.Session, query: str, variables: Dict[str, Any]) -> Dict[str, Any]:
    response = session.post(
        GRAPHQL_URL,
        headers=HEADERS,
        json={"query": query, "variables": variables},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    if "errors" in data:
        raise RuntimeError(f"GraphQL errors: {data['errors']}")
    return data["data"]


def fetch_contracts_light(session: requests.Session, date_from: str, date_to: str) -> List[Dict[str, Any]]:
    date_filter = {"crdate": [date_from, date_to]}
    after: Optional[int] = None
    contracts: List[Dict[str, Any]] = []

    while True:
        variables = {"filter": date_filter, "limit": PAGE_SIZE, "after": after}
        data = gql(session, CONTRACTS_LIGHT_QUERY, variables)
        page = data["Contract"]
        if not page:
            break
        contracts.extend(page)
        after = page[-1]["id"]

    return contracts


def fetch_subjects(session: requests.Session, pids: List[Optional[int]]) -> Dict[int, Dict[str, Any]]:
    unique_pids = list({pid for pid in pids if pid is not None})
    result: Dict[int, Dict[str, Any]] = {}
    for i in range(0, len(unique_pids), SUBJECT_CHUNK_SIZE):
        chunk = unique_pids[i : i + SUBJECT_CHUNK_SIZE]
        data = gql(session, SUBJECTS_QUERY, {"filter": {"pid": chunk}, "limit": len(chunk)})
        for subject in data["Subjects"]:
            result[subject["pid"]] = subject
    return result


def fetch_details_for_ids(session: requests.Session, contract_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    details_map: Dict[int, Dict[str, Any]] = {}
    for i in range(0, len(contract_ids), DETAIL_BATCH):
        batch = contract_ids[i : i + DETAIL_BATCH]
        data = gql(session, CONTRACTS_DETAILS_QUERY, {"filter": {"id": batch}, "limit": len(batch)})
        for contract in data["Contract"]:
            details_map[contract["id"]] = contract
    return details_map


def to_bin_str(value: Optional[Any]) -> str:
    if value is None:
        return ""
    bin_string = str(value).strip()
    if bin_string.endswith(".0"):
        bin_string = bin_string[:-2]
    digits_only = "".join(ch for ch in bin_string if ch.isdigit())
    return digits_only.zfill(12) if digits_only else ""


def build_pdf_url(file_obj: Optional[Any]) -> Optional[str]:
    if not file_obj:
        return None
    if isinstance(file_obj, list):
        file_obj = file_obj[0] if file_obj else None
        if not file_obj:
            return None
    file_path = file_obj.get("filePath") if isinstance(file_obj, dict) else None
    if not file_path:
        return None
    base_url = "https://ows.goszakup.gov.kz"
    if file_path.startswith(("http://", "https://")):
        return file_path
    if file_path.startswith("/"):
        return base_url + file_path
    return f"{base_url}/{file_path}"


def build_contract_page_url(contract_id: Optional[int]) -> Optional[str]:
    if contract_id is None:
        return None
    return f"https://www.goszakup.gov.kz/ru/egzcontract/cpublic/show/{contract_id}"


def extract_region_method_tru_extra(details_contract: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    regions: Set[str] = set()
    methods: Set[str] = set()
    tru_codes: Set[str] = set()
    extra_descs: Set[str] = set()

    contract_units = details_contract.get("ContractUnits") or []
    for unit in contract_units:
        plans = unit.get("Plans") or {}

        trade_method = plans.get("RefTradeMethods") or {}
        if trade_method.get("nameRu"):
            methods.add(trade_method["nameRu"])

        tru_code = plans.get("refEnstruCode")
        if tru_code:
            tru_codes.add(str(tru_code).strip())

        extra_desc = plans.get("extraDescRu")
        if extra_desc:
            extra_descs.add(str(extra_desc).strip())

        plans_kato = plans.get("PlansKato") or []
        for kato_item in plans_kato:
            ref_kato = (kato_item.get("RefKato") or {}).get("nameRu")
            full_place = kato_item.get("fullDeliveryPlaceNameRu")
            if ref_kato:
                regions.add(ref_kato)
            elif full_place:
                regions.add(full_place)

    return (
        "; ".join(sorted(regions)) if regions else None,
        "; ".join(sorted(methods)) if methods else None,
        "; ".join(sorted(tru_codes)) if tru_codes else None,
        "; ".join(sorted(extra_descs)) if extra_descs else None,
    )


def parse_crdate(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def filter_contracts_by_window(contracts: List[Dict[str, Any]], start: datetime, end: datetime) -> List[Dict[str, Any]]:
    filtered: List[Dict[str, Any]] = []
    for c in contracts:
        dt = parse_crdate(c.get("crdate"))
        if not dt:
            continue
        local_dt = dt.astimezone(TZ)
        if start <= local_dt < end:
            filtered.append(c)
    return filtered


def build_csv_for_window(start: datetime, end: datetime) -> Tuple[pd.DataFrame, str]:
    date_from = start.date().isoformat()
    date_to = end.date().isoformat()

    with requests.Session() as session:
        contracts = fetch_contracts_light(session, date_from, date_to)

        min_sum = MIN_SUM_MLN * 1_000_000
        contracts = [
            c
            for c in contracts
            if c.get("contractSumWnds") is not None
            and float(c["contractSumWnds"]) >= min_sum
        ]

        contracts = filter_contracts_by_window(contracts, start, end)

        if not contracts:
            return pd.DataFrame(), ""

        contracts.sort(key=lambda x: x["crdate"], reverse=True)

        all_subject_ids = [c["customerId"] for c in contracts] + [c["supplierId"] for c in contracts]
        subjects = fetch_subjects(session, all_subject_ids)

        contract_ids = [c["id"] for c in contracts]
        details_map = fetch_details_for_ids(session, contract_ids)

        rows = []
        for contract in contracts:
            customer = subjects.get(contract.get("customerId"), {})
            supplier = subjects.get(contract.get("supplierId"), {})

            details = details_map.get(contract.get("id"), {})
            if details:
                region, method, tru_code, extra_desc = extract_region_method_tru_extra(details)
            else:
                region = method = tru_code = extra_desc = None

            pdf_url = build_pdf_url(details.get("File")) if details else None
            page_url = build_contract_page_url(contract.get("id"))

            status_name = None
            ref_status = contract.get("RefContractStatus")
            if isinstance(ref_status, dict):
                status_name = ref_status.get("nameRu")

            rows.append(
                {
                    "Номер договора": contract.get("contractNumber") or contract.get("contractNumberSys"),
                    "Дата появления": contract.get("crdate"),
                    "Дата окончания договора": contract.get("ecEndDate"),
                    "Сумма с НДС": contract.get("contractSumWnds"),
                    "Статус договора": status_name,
                    "Заказчик": customer.get("fullNameRu") or customer.get("nameRu"),
                    "БИН заказчика": to_bin_str(contract.get("customerBin")),
                    "Поставщик": supplier.get("fullNameRu") or supplier.get("nameRu"),
                    "БИН поставщика": to_bin_str(contract.get("supplierBiin")),
                    "Код ТРУ": tru_code,
                    "Регион": region,
                    "Доп.характеристика": extra_desc,
                    "Телефон победителя": supplier.get("phone"),
                    "Email победителя": supplier.get("email"),
                    "Способ закупки": method,
                    "Ссылка на страницу договора": page_url,
                    "Ссылка на PDF договора": pdf_url,
                    "Описание": contract.get("descriptionRu"),
                }
            )

        df = pd.DataFrame(rows)
        df.replace("", pd.NA, inplace=True)
        df = df.dropna(subset=["Сумма с НДС", "Код ТРУ"])

        filename = f"latest_contracts_modified_{start.strftime('%Y%m%d_%H%M')}_{end.strftime('%H%M')}.csv"
        file_path = os.path.join(CSV_DIR, filename)
        df.to_csv(file_path, index=False, encoding="utf-8-sig")
        return df, file_path


def compute_windows(now: datetime, last_end: Optional[datetime]) -> List[Tuple[datetime, datetime]]:
    current_hour_start = now.replace(minute=0, second=0, microsecond=0)
    if last_end is None:
        # send previous full hour only
        start = current_hour_start - timedelta(hours=1)
        return [(start, current_hour_start)]

    windows: List[Tuple[datetime, datetime]] = []
    cursor = last_end
    while cursor < current_hour_start:
        windows.append((cursor, cursor + timedelta(hours=1)))
        cursor += timedelta(hours=1)
    return windows


def run_hourly_cycle() -> None:
    token = get_bot_token()
    if not token:
        st.error("TG_BOT_TOKEN не задан в Streamlit Secrets.")
        return

    state = load_state()
    try:
        state = fetch_updates(token, state)
    except requests.HTTPError as e:
        if "409" in str(e):
            st.error("Telegram 409 Conflict: другой процесс читает getUpdates. Останови локального бота.")
        else:
            st.error(f"Ошибка Telegram API: {e}")
        return

    if not state.chat_ids:
        st.warning("Нет подписчиков. Пользователь должен нажать /start в боте.")

    now_local = datetime.now(TZ)
    last_end = None
    if state.last_sent_end_iso:
        try:
            last_end = datetime.fromisoformat(state.last_sent_end_iso)
        except ValueError:
            last_end = None

    windows = compute_windows(now_local, last_end)
    if not windows:
        st.info("Пока нет завершенного часа для отправки.")
        save_state(state)
        return

    for start, end in windows:
        df, file_path = build_csv_for_window(start, end)
        if df.empty:
            msg = f"За период {start.strftime('%Y-%m-%d %H:%M')}–{end.strftime('%H:%M')} (Алматы) договоров не было."
            for chat_id in sorted(state.chat_ids):
                send_message(token, chat_id, msg)
        else:
            for chat_id in sorted(state.chat_ids):
                send_document(token, chat_id, file_path)

        state.last_sent_end_iso = end.isoformat()
        save_state(state)


st.title("Contracts Telegram Streamlit")

st.write("Часовой пояс: Asia/Almaty")

if AUTO_RUN_ON_LOAD and not st.session_state.get("ran_once"):
    run_hourly_cycle()
    st.session_state["ran_once"] = True

token = get_bot_token()
state_preview = load_state()

st.write(f"Подписчиков: {len(state_preview.chat_ids)}")
if state_preview.last_sent_end_iso:
    st.write(f"Последний час отправки: {state_preview.last_sent_end_iso}")

col1, col2 = st.columns(2)
with col1:
    if st.button("Sync subscribers"):
        try:
            state_preview = fetch_updates(token, state_preview)
            save_state(state_preview)
            st.success(f"Синхронизировано. Подписчиков: {len(state_preview.chat_ids)}")
        except requests.HTTPError as e:
            st.error(f"Ошибка Telegram API: {e}")

with col2:
    if st.button("Reset webhook"):
        if not token:
            st.error("TG_BOT_TOKEN не задан.")
        else:
            try:
                api_get(token, "deleteWebhook", {})
                st.success("Webhook сброшен.")
            except requests.HTTPError as e:
                st.error(f"Ошибка Telegram API: {e}")

if st.button("Run now"):
    run_hourly_cycle()

st.caption("Этот запуск проверяет подписчиков и отправляет рассылку за завершенные часы.")
