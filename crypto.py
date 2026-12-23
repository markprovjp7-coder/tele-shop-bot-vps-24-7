"""Quản lý cấu hình Crypto (Binance Pay, USDT TRC20/BEP20) & kiểm tra giao dịch TRC20 qua TronGrid."""
import logging

import aiohttp

import config
import services as S

log = logging.getLogger(__name__)
USDT_TRC20_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


async def get_crypto_config() -> dict:
    """Đọc cấu hình Binance Pay / USDT từ DB settings, fallback sang biến môi trường trong config."""
    rate_raw = await S.get_setting("usdt_rate", str(config.USDT_RATE))
    try:
        usdt_rate = float(str(rate_raw).replace(",", ".").strip())
        if usdt_rate <= 0:
            usdt_rate = float(config.USDT_RATE or 26000)
    except (TypeError, ValueError):
        usdt_rate = float(config.USDT_RATE or 26000)

    trc20 = (await S.get_setting("usdt_trc20_address", config.USDT_TRC20_ADDRESS or "")).strip()
    bep20 = (await S.get_setting("usdt_bep20_address", config.USDT_BEP20_ADDRESS or "")).strip()
    binance_pay_id = (await S.get_setting("binance_pay_id", config.BINANCE_PAY_ID or "")).strip()
    trongrid_api_key = (await S.get_setting("trongrid_api_key", config.TRONGRID_API_KEY or "")).strip()

    return {
        "usdt_rate": usdt_rate,
        "trc20": trc20,
        "bep20": bep20,
        "binance_pay_id": binance_pay_id,
        "trongrid_api_key": trongrid_api_key,
    }


async def check_trc20(txid: str) -> float | None:
    """Trả về số USDT nhận được của TXID tới ví shop, hoặc None."""
    cfg = await get_crypto_config()
    trc20_addr = cfg["trc20"]
    api_key = cfg["trongrid_api_key"]
    if not trc20_addr:
        return None
    url = f"https://api.trongrid.io/v1/accounts/{trc20_addr}/transactions/trc20"
    params = {"only_to": "true", "limit": "200", "contract_address": USDT_TRC20_CONTRACT}
    headers = {"TRON-PRO-API-KEY": api_key} if api_key else {}
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, params=params, headers=headers,
                             timeout=aiohttp.ClientTimeout(total=20)) as r:
                data = await r.json()
    except Exception as e:  # noqa
        log.warning("TronGrid error: %s", e)
        return None
    for tx in data.get("data", []):
        if tx.get("transaction_id", "").lower() == txid.lower() and tx.get("to") == trc20_addr:
            dec = int((tx.get("token_info") or {}).get("decimals", 6))
            return int(tx["value"]) / (10 ** dec)
    return None
