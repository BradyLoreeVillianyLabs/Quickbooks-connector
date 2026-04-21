import os
import sqlite3
import hmac
import hashlib
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

import requests
from flask import Flask, Response, request
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

# =========================
# Configuration
# =========================
QBWC_USERNAME = os.getenv("QBWC_USERNAME", "qbwc_user")
QBWC_PASSWORD = os.getenv("QBWC_PASSWORD", "change_me")
COMPANY_FILE = os.getenv("QB_COMPANY_FILE", "")
APP_UNIQUE_NAME = os.getenv("QBWC_APP_NAME", "Woo QBWC Bridge")
APP_DESCRIPTION = os.getenv("QBWC_APP_DESCRIPTION", "WooCommerce to QuickBooks Desktop bridge")
OWNER_ID = os.getenv("QBWC_OWNER_ID", "{57F3B9B1-86F1-4fcc-B1EE-566DE1813D20}")
FILE_ID = os.getenv("QBWC_FILE_ID", "{90A44FB5-33D9-4815-AC85-BC87A7E7D1EB}")
SOAP_TICKET_PREFIX = os.getenv("SOAP_TICKET_PREFIX", "woo-qbwc")
SERVER_HOST = os.getenv("SERVER_HOST", "http://127.0.0.1:8000")
MINUTES_BETWEEN_RUNS = os.getenv("MINUTES_BETWEEN_RUNS", "5")

WOO_BASE_URL = os.getenv("WOO_BASE_URL", "https://example.com")
WOO_CONSUMER_KEY = os.getenv("WOO_CONSUMER_KEY", "ck_xxx")
WOO_CONSUMER_SECRET = os.getenv("WOO_CONSUMER_SECRET", "cs_xxx")
WOO_ORDER_STATUSES = [s.strip() for s in os.getenv("WOO_ORDER_STATUSES", "processing,completed").split(",") if s.strip()]
WOO_TIMEOUT = int(os.getenv("WOO_TIMEOUT", "30"))
VERIFY_SSL = os.getenv("VERIFY_SSL", "true").lower() == "true"

QB_CUSTOMER_NAME_MODE = os.getenv("QB_CUSTOMER_NAME_MODE", "billing_name")  # billing_name|email|order_id
QB_SALES_TAX_ITEM = os.getenv("QB_SALES_TAX_ITEM", "")
QB_SHIPPING_ITEM = os.getenv("QB_SHIPPING_ITEM", "Shipping")
QB_DISCOUNT_ITEM = os.getenv("QB_DISCOUNT_ITEM", "Discount")
QB_INVOICE_CLASS = os.getenv("QB_INVOICE_CLASS", "")
QB_TEMPLATE = os.getenv("QB_TEMPLATE", "")
QB_AR_ACCOUNT = os.getenv("QB_AR_ACCOUNT", "")
POST_AS = os.getenv("POST_AS", "Invoice")  # Invoice|SalesReceipt
MARK_ORDER_NOTE = os.getenv("MARK_ORDER_NOTE", "true").lower() == "true"
SHOULD_SYNC_PRODUCTS = os.getenv("SHOULD_SYNC_PRODUCTS", "false").lower() == "true"

DB_PATH = os.getenv("DB_PATH", "qbwc_bridge.db")
SHARED_SECRET = os.getenv("SHARED_SECRET", "replace_this_with_random_secret")

# =========================
# Database
# =========================
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    woo_order_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    qb_txn_id TEXT,
    qb_edit_sequence TEXT,
    last_error TEXT,
    synced_at TEXT,
    raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    woo_product_id INTEGER PRIMARY KEY,
    sku TEXT,
    name TEXT NOT NULL,
    qb_list_id TEXT,
    qb_edit_sequence TEXT,
    last_error TEXT,
    synced_at TEXT,
    raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    last_action TEXT,
    state TEXT NOT NULL
);
"""


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = db()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


init_db()

# =========================
# Utility helpers
# =========================
def now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def xml_escape(value: Any) -> str:
    return escape(str(value if value is not None else ""), {'"': '&quot;', "'": '&apos;'})


def make_ticket() -> str:
    seed = f"{SOAP_TICKET_PREFIX}:{datetime.utcnow().timestamp()}".encode()
    return hmac.new(SHARED_SECRET.encode(), seed, hashlib.sha256).hexdigest()


def create_ticket() -> str:
    ticket = make_ticket()
    conn = db()
    try:
        conn.execute(
            "INSERT INTO tickets (ticket, created_at, last_action, state) VALUES (?, ?, ?, ?)",
            (ticket, now_iso(), "authenticate", "active"),
        )
        conn.commit()
    finally:
        conn.close()
    return ticket


def touch_ticket(ticket: str, action: str) -> None:
    conn = db()
    try:
        conn.execute(
            "UPDATE tickets SET last_action = ? WHERE ticket = ?",
            (action, ticket),
        )
        conn.commit()
    finally:
        conn.close()


def valid_ticket(ticket: str) -> bool:
    conn = db()
    try:
        row = conn.execute("SELECT ticket FROM tickets WHERE ticket = ? AND state = 'active'", (ticket,)).fetchone()
        return row is not None
    finally:
        conn.close()


def close_ticket(ticket: str) -> None:
    conn = db()
    try:
        conn.execute("UPDATE tickets SET state = 'closed', last_action = 'closeConnection' WHERE ticket = ?", (ticket,))
        conn.commit()
    finally:
        conn.close()


def woo_get(path: str, params: Optional[Dict[str, Any]] = None) -> Any:
    url = f"{WOO_BASE_URL.rstrip('/')}{path}"
    response = requests.get(
        url,
        params=params,
        auth=(WOO_CONSUMER_KEY, WOO_CONSUMER_SECRET),
        timeout=WOO_TIMEOUT,
        verify=VERIFY_SSL,
        headers={"Accept": "application/json"},
    )
    response.raise_for_status()
    return response.json()


def woo_post(path: str, payload: Dict[str, Any]) -> Any:
    url = f"{WOO_BASE_URL.rstrip('/')}{path}"
    response = requests.post(
        url,
        json=payload,
        auth=(WOO_CONSUMER_KEY, WOO_CONSUMER_SECRET),
        timeout=WOO_TIMEOUT,
        verify=VERIFY_SSL,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    response.raise_for_status()
    return response.json()


def fetch_unsynced_orders(limit: int = 10) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    per_page = min(limit, 100)
    for status in WOO_ORDER_STATUSES:
        orders = woo_get(
            "/wp-json/wc/v3/orders",
            {"status": status, "per_page": per_page, "orderby": "date", "order": "asc"},
        )
        for order in orders:
            if not is_order_synced(order["id"]):
                results.append(order)
                if len(results) >= limit:
                    return results
    return results


def fetch_unsynced_products(limit: int = 10) -> List[Dict[str, Any]]:
    products = woo_get(
        "/wp-json/wc/v3/products",
        {"per_page": min(limit, 100), "orderby": "date", "order": "asc"},
    )
    results = []
    for product in products:
        if not is_product_synced(product["id"]):
            results.append(product)
            if len(results) >= limit:
                break
    return results


def is_order_synced(order_id: int) -> bool:
    conn = db()
    try:
        row = conn.execute("SELECT qb_txn_id FROM orders WHERE woo_order_id = ? AND qb_txn_id IS NOT NULL", (order_id,)).fetchone()
        return row is not None
    finally:
        conn.close()


def is_product_synced(product_id: int) -> bool:
    conn = db()
    try:
        row = conn.execute("SELECT qb_list_id FROM products WHERE woo_product_id = ? AND qb_list_id IS NOT NULL", (product_id,)).fetchone()
        return row is not None
    finally:
        conn.close()


def store_order_pending(order: Dict[str, Any]) -> None:
    import json
    conn = db()
    try:
        conn.execute(
            """
            INSERT INTO orders (woo_order_id, status, raw_json)
            VALUES (?, ?, ?)
            ON CONFLICT(woo_order_id) DO UPDATE SET status=excluded.status, raw_json=excluded.raw_json
            """,
            (order["id"], order.get("status", "unknown"), json.dumps(order)),
        )
        conn.commit()
    finally:
        conn.close()


def store_product_pending(product: Dict[str, Any]) -> None:
    import json
    conn = db()
    try:
        conn.execute(
            """
            INSERT INTO products (woo_product_id, sku, name, raw_json)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(woo_product_id) DO UPDATE SET sku=excluded.sku, name=excluded.name, raw_json=excluded.raw_json
            """,
            (product["id"], product.get("sku") or "", product.get("name", ""), json.dumps(product)),
        )
        conn.commit()
    finally:
        conn.close()


def mark_order_synced(order_id: int, txn_id: Optional[str] = None, edit_sequence: Optional[str] = None) -> None:
    conn = db()
    try:
        conn.execute(
            "UPDATE orders SET qb_txn_id = ?, qb_edit_sequence = ?, last_error = NULL, synced_at = ? WHERE woo_order_id = ?",
            (txn_id, edit_sequence, now_iso(), order_id),
        )
        conn.commit()
    finally:
        conn.close()


def mark_product_synced(product_id: int, list_id: Optional[str] = None, edit_sequence: Optional[str] = None) -> None:
    conn = db()
    try:
        conn.execute(
            "UPDATE products SET qb_list_id = ?, qb_edit_sequence = ?, last_error = NULL, synced_at = ? WHERE woo_product_id = ?",
            (list_id, edit_sequence, now_iso(), product_id),
        )
        conn.commit()
    finally:
        conn.close()


def mark_order_error(order_id: int, error: str) -> None:
    conn = db()
    try:
        conn.execute("UPDATE orders SET last_error = ? WHERE woo_order_id = ?", (error[:1000], order_id))
        conn.commit()
    finally:
        conn.close()


def mark_product_error(product_id: int, error: str) -> None:
    conn = db()
    try:
        conn.execute("UPDATE products SET last_error = ? WHERE woo_product_id = ?", (error[:1000], product_id))
        conn.commit()
    finally:
        conn.close()


def choose_customer_name(order: Dict[str, Any]) -> str:
    billing = order.get("billing", {}) or {}
    first = (billing.get("first_name") or "").strip()
    last = (billing.get("last_name") or "").strip()
    email = (billing.get("email") or "").strip()
    if QB_CUSTOMER_NAME_MODE == "email" and email:
        return email[:41]
    if QB_CUSTOMER_NAME_MODE == "order_id":
        return f"Woo Order {order['id']}"[:41]
    full = f"{first} {last}".strip() or email or f"Woo Customer {order['id']}"
    return full[:41]


def item_name_from_line(line: Dict[str, Any]) -> str:
    sku = (line.get("sku") or "").strip()
    if sku:
        return sku[:31]
    name = (line.get("name") or "Item").strip()
    return name[:31]


def sanitize_decimal(value: Any) -> str:
    try:
        return f"{float(value):.2f}"
    except Exception:
        return "0.00"


def build_invoice_qbxml(order: Dict[str, Any], request_id: str = "1") -> str:
    customer_name = choose_customer_name(order)
    txn_date = (order.get("date_created") or now_iso())[:10]
    lines_xml = []

    for line in order.get("line_items", []):
        qty = sanitize_decimal(line.get("quantity", 1))
        rate = sanitize_decimal(line.get("price", 0))
        amount = sanitize_decimal(line.get("total", 0))
        item_name = item_name_from_line(line)
        desc = (line.get("name") or item_name)[:4095]

        lines_xml.append(
            f"""
            <InvoiceLineAdd>
              <ItemRef><FullName>{xml_escape(item_name)}</FullName></ItemRef>
              <Desc>{xml_escape(desc)}</Desc>
              <Quantity>{qty}</Quantity>
              <Rate>{rate}</Rate>
              <Amount>{amount}</Amount>
            </InvoiceLineAdd>
            """.strip()
        )

    shipping_total = float(order.get("shipping_total") or 0)
    if shipping_total > 0:
        lines_xml.append(
            f"""
            <InvoiceLineAdd>
              <ItemRef><FullName>{xml_escape(QB_SHIPPING_ITEM[:31])}</FullName></ItemRef>
              <Desc>WooCommerce shipping</Desc>
              <Amount>{sanitize_decimal(shipping_total)}</Amount>
            </InvoiceLineAdd>
            """.strip()
        )

    discount_total = float(order.get("discount_total") or 0)
    if discount_total > 0:
        lines_xml.append(
            f"""
            <InvoiceLineAdd>
              <ItemRef><FullName>{xml_escape(QB_DISCOUNT_ITEM[:31])}</FullName></ItemRef>
              <Desc>WooCommerce discount</Desc>
              <Amount>-{sanitize_decimal(discount_total)}</Amount>
            </InvoiceLineAdd>
            """.strip()
        )

    sales_tax_xml = ""
    total_tax = float(order.get("total_tax") or 0)
    if total_tax > 0 and QB_SALES_TAX_ITEM:
        sales_tax_xml = f"<SalesTaxItemRef><FullName>{xml_escape(QB_SALES_TAX_ITEM[:31])}</FullName></SalesTaxItemRef>"

    class_xml = f"<ClassRef><FullName>{xml_escape(QB_INVOICE_CLASS[:31])}</FullName></ClassRef>" if QB_INVOICE_CLASS else ""
    template_xml = f"<TemplateRef><FullName>{xml_escape(QB_TEMPLATE[:31])}</FullName></TemplateRef>" if QB_TEMPLATE else ""
    ar_xml = f"<ARAccountRef><FullName>{xml_escape(QB_AR_ACCOUNT[:31])}</FullName></ARAccountRef>" if QB_AR_ACCOUNT else ""

    return f"""<?xml version=\"1.0\" encoding=\"utf-8\"?>
<?qbxml version=\"13.0\"?>
<QBXML>
  <QBXMLMsgsRq onError=\"stopOnError\">
    <InvoiceAddRq requestID=\"{xml_escape(request_id)}\">
      <InvoiceAdd>
        <CustomerRef><FullName>{xml_escape(customer_name)}</FullName></CustomerRef>
        {ar_xml}
        {template_xml}
        <TxnDate>{txn_date}</TxnDate>
        <RefNumber>WEB-{order['id']}</RefNumber>
        {class_xml}
        <Memo>{xml_escape(f"Woo order #{order['id']}")}</Memo>
        {sales_tax_xml}
        {''.join(lines_xml)}
      </InvoiceAdd>
    </InvoiceAddRq>
  </QBXMLMsgsRq>
</QBXML>
"""


def build_salesreceipt_qbxml(order: Dict[str, Any], request_id: str = "1") -> str:
    customer_name = choose_customer_name(order)
    txn_date = (order.get("date_created") or now_iso())[:10]
    lines_xml = []

    for line in order.get("line_items", []):
        qty = sanitize_decimal(line.get("quantity", 1))
        rate = sanitize_decimal(line.get("price", 0))
        amount = sanitize_decimal(line.get("total", 0))
        item_name = item_name_from_line(line)
        desc = (line.get("name") or item_name)[:4095]
        lines_xml.append(
            f"""
            <SalesReceiptLineAdd>
              <ItemRef><FullName>{xml_escape(item_name)}</FullName></ItemRef>
              <Desc>{xml_escape(desc)}</Desc>
              <Quantity>{qty}</Quantity>
              <Rate>{rate}</Rate>
              <Amount>{amount}</Amount>
            </SalesReceiptLineAdd>
            """.strip()
        )

    return f"""<?xml version=\"1.0\" encoding=\"utf-8\"?>
<?qbxml version=\"13.0\"?>
<QBXML>
  <QBXMLMsgsRq onError=\"stopOnError\">
    <SalesReceiptAddRq requestID=\"{xml_escape(request_id)}\">
      <SalesReceiptAdd>
        <CustomerRef><FullName>{xml_escape(customer_name)}</FullName></CustomerRef>
        <TxnDate>{txn_date}</TxnDate>
        <RefNumber>WEB-{order['id']}</RefNumber>
        <Memo>{xml_escape(f"Woo order #{order['id']}")}</Memo>
        {''.join(lines_xml)}
      </SalesReceiptAdd>
    </SalesReceiptAddRq>
  </QBXMLMsgsRq>
</QBXML>
"""


def build_iteminventoryadd_qbxml(product: Dict[str, Any], request_id: str = "1") -> str:
    sku = (product.get("sku") or "").strip()[:31]
    name = sku or (product.get("name") or f"Woo Product {product['id']}")[:31]
    sales_desc = (product.get("short_description") or product.get("description") or product.get("name") or "")[:4095]
    price = sanitize_decimal(product.get("regular_price") or product.get("price") or 0)
    qty = int(float(product.get("stock_quantity") or 0)) if product.get("stock_quantity") is not None else 0

    return f"""<?xml version=\"1.0\" encoding=\"utf-8\"?>
<?qbxml version=\"13.0\"?>
<QBXML>
  <QBXMLMsgsRq onError=\"stopOnError\">
    <ItemInventoryAddRq requestID=\"{xml_escape(request_id)}\">
      <ItemInventoryAdd>
        <Name>{xml_escape(name)}</Name>
        <SalesDesc>{xml_escape(sales_desc)}</SalesDesc>
        <SalesPrice>{price}</SalesPrice>
        <QuantityOnHand>{qty}</QuantityOnHand>
      </ItemInventoryAdd>
    </ItemInventoryAddRq>
  </QBXMLMsgsRq>
</QBXML>
"""


def pending_work() -> List[Tuple[str, int, str, Dict[str, Any]]]:
    work: List[Tuple[str, int, str, Dict[str, Any]]] = []
    if SHOULD_SYNC_PRODUCTS:
        for product in fetch_unsynced_products(limit=5):
            store_product_pending(product)
            work.append(("product", product["id"], product.get("name", ""), product))

    for order in fetch_unsynced_orders(limit=5):
        store_order_pending(order)
        work.append(("order", order["id"], f"Woo order #{order['id']}", order))
    return work


def build_next_request() -> Tuple[Optional[str], Optional[Tuple[str, int]]]:
    work = pending_work()
    if not work:
        return None, None

    entity_type, entity_id, _label, payload = work[0]
    if entity_type == "product":
        return build_iteminventoryadd_qbxml(payload, request_id=f"product-{entity_id}"), (entity_type, entity_id)
    if POST_AS.lower() == "salesreceipt":
        return build_salesreceipt_qbxml(payload, request_id=f"order-{entity_id}"), (entity_type, entity_id)
    return build_invoice_qbxml(payload, request_id=f"order-{entity_id}"), (entity_type, entity_id)


def parse_status_code(response_xml: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    import re
    code = None
    message = None
    identifier = None

    m = re.search(r'statusCode="([^"]+)"', response_xml)
    if m:
        code = m.group(1)
    m = re.search(r'statusMessage="([^"]+)"', response_xml)
    if m:
        message = m.group(1)
    for tag in ("TxnID", "ListID"):
        m = re.search(fr'<{tag}>([^<]+)</{tag}>', response_xml)
        if m:
            identifier = m.group(1)
            break
    m = re.search(r'<EditSequence>([^<]+)</EditSequence>', response_xml)
    edit_sequence = m.group(1) if m else None
    return code, message, f"{identifier}|{edit_sequence or ''}" if identifier else None


def parse_request_id_from_response(response_xml: str) -> Optional[str]:
    import re
    m = re.search(r'requestID="([^"]+)"', response_xml)
    return m.group(1) if m else None


def handle_qb_response(response_xml: str) -> int:
    request_id = parse_request_id_from_response(response_xml)
    if not request_id:
        return 100

    entity_type, _, entity_id_str = request_id.partition("-")
    if not entity_id_str.isdigit():
        return 100

    entity_id = int(entity_id_str)
    code, message, identifier_blob = parse_status_code(response_xml)

    if code in ("0", None):
        identifier = None
        edit_sequence = None
        if identifier_blob:
            parts = identifier_blob.split("|", 1)
            identifier = parts[0]
            edit_sequence = parts[1] if len(parts) > 1 else None
        if entity_type == "order":
            mark_order_synced(entity_id, identifier, edit_sequence)
            if MARK_ORDER_NOTE:
                try:
                    woo_post(f"/wp-json/wc/v3/orders/{entity_id}/notes", {"note": "Synced to QuickBooks Desktop", "customer_note": False})
                except Exception:
                    pass
        elif entity_type == "product":
            mark_product_synced(entity_id, identifier, edit_sequence)
        return 50

    error = f"QB status {code}: {message or 'Unknown error'}"
    if entity_type == "order":
        mark_order_error(entity_id, error)
    elif entity_type == "product":
        mark_product_error(entity_id, error)
    return 100

# =========================
# SOAP helpers
# =========================
def soap_envelope(body: str) -> str:
    return f"""<?xml version=\"1.0\" encoding=\"utf-8\"?>
<soap:Envelope xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\"
               xmlns:xsd=\"http://www.w3.org/2001/XMLSchema\"
               xmlns:soap=\"http://schemas.xmlsoap.org/soap/envelope/\">
  <soap:Body>
    {body}
  </soap:Body>
</soap:Envelope>"""


def soap_response(method: str, result_xml: str) -> Response:
    body = f"<{method}Response xmlns=\"http://developer.intuit.com/\"><{method}Result>{result_xml}</{method}Result></{method}Response>"
    return Response(soap_envelope(body), mimetype="text/xml; charset=utf-8")


def soap_response_array(method: str, values: List[str]) -> Response:
    inner = "".join(f"<string>{xml_escape(v)}</string>" for v in values)
    body = f"<{method}Response xmlns=\"http://developer.intuit.com/\"><{method}Result>{inner}</{method}Result></{method}Response>"
    return Response(soap_envelope(body), mimetype="text/xml; charset=utf-8")


def get_tag_value(xml_text: str, tag: str) -> str:
    import re
    match = re.search(fr"<{tag}>(.*?)</{tag}>", xml_text, re.DOTALL)
    return match.group(1) if match else ""

# =========================
# QBWC SOAP endpoint
# =========================
@app.route("/qbwc", methods=["POST", "GET"])
def qbwc() -> Response:
    if request.method == "GET":
        return Response("QBWC bridge online", mimetype="text/plain")

    xml_text = request.data.decode("utf-8", errors="ignore")

    if "<authenticate>" in xml_text:
        username = get_tag_value(xml_text, "strUserName")
        password = get_tag_value(xml_text, "strPassword")
        if username == QBWC_USERNAME and password == QBWC_PASSWORD:
            ticket = create_ticket()
            return soap_response_array("authenticate", [ticket, COMPANY_FILE])
        return soap_response_array("authenticate", ["nvu", ""])

    if "<sendRequestXML>" in xml_text:
        ticket = get_tag_value(xml_text, "ticket")
        if not valid_ticket(ticket):
            return soap_response("sendRequestXML", "")
        touch_ticket(ticket, "sendRequestXML")
        qbxml, _meta = build_next_request()
        return soap_response("sendRequestXML", xml_escape(qbxml or ""))

    if "<receiveResponseXML>" in xml_text:
        ticket = get_tag_value(xml_text, "ticket")
        if not valid_ticket(ticket):
            return soap_response("receiveResponseXML", "100")
        touch_ticket(ticket, "receiveResponseXML")
        response_xml = get_tag_value(xml_text, "response")
        percent = handle_qb_response(response_xml)
        return soap_response("receiveResponseXML", str(percent))

    if "<getLastError>" in xml_text:
        ticket = get_tag_value(xml_text, "ticket")
        if valid_ticket(ticket):
            touch_ticket(ticket, "getLastError")
        return soap_response("getLastError", "No error")

    if "<closeConnection>" in xml_text:
        ticket = get_tag_value(xml_text, "ticket")
        if valid_ticket(ticket):
            close_ticket(ticket)
        return soap_response("closeConnection", "OK")

    if "<serverVersion>" in xml_text:
        return soap_response("serverVersion", "1.0.0")

    if "<clientVersion>" in xml_text:
        return soap_response("clientVersion", "")

    if "<connectionError>" in xml_text:
        return soap_response("connectionError", "done")

    return Response(soap_envelope("<unknownResponse xmlns=\"http://developer.intuit.com/\">Unsupported request</unknownResponse>"), mimetype="text/xml; charset=utf-8")

# =========================
# Health/debug routes
# =========================
@app.route("/health", methods=["GET"])
def health() -> Response:
    return Response("ok", mimetype="text/plain")


@app.route("/qwc", methods=["GET"])
def qwc_file() -> Response:
    xml_text = f"""<?xml version=\"1.0\"?>
<QBWCXML>
  <AppName>{xml_escape(APP_UNIQUE_NAME)}</AppName>
  <AppID></AppID>
  <AppURL>{xml_escape(SERVER_HOST.rstrip('/') + '/qbwc')}</AppURL>
  <AppDescription>{xml_escape(APP_DESCRIPTION)}</AppDescription>
  <AppSupport>{xml_escape(SERVER_HOST.rstrip('/') + '/health')}</AppSupport>
  <UserName>{xml_escape(QBWC_USERNAME)}</UserName>
  <OwnerID>{xml_escape(OWNER_ID)}</OwnerID>
  <FileID>{xml_escape(FILE_ID)}</FileID>
  <QBType>QBFS</QBType>
  <Scheduler>
    <RunEveryNMinutes>{xml_escape(MINUTES_BETWEEN_RUNS)}</RunEveryNMinutes>
  </Scheduler>
  <IsReadOnly>false</IsReadOnly>
</QBWCXML>
"""
    return Response(xml_text, mimetype="text/xml; charset=utf-8")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
