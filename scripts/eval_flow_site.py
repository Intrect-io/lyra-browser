"""Suite ``flow`` of ``eval_visual.py``: multi-step tasks, where the cost is round trips.

The visual suites ask whether an agent can see; this one asks how many calls it takes to
do ordinary work that needs several actions across more than one state of a page: a
wizard, a search with a filter, rows edited one by one, settings spread over tabs, a form
inside an iframe, a cookie banner in front of a form, a cart, a form that rejects a value.
Nothing here is hidden in pixels: the answer is in the goal and the page's text. What is
measured is success, and the number of tool calls and seconds it took.

Each page holds its states itself (views shown and hidden by script), so no task needs a
form navigation or a consent; the page reports what was done through ``report()`` and the
server decides, as in the other suites. Every round shuffles the layout (orders, decoys),
never the goal.
"""

from __future__ import annotations

import html
import random
from typing import Any

GOALS_FLOW: dict[str, str] = {
    "flow_wizard": (
        "Sign up through the three-step form: name Ada Lovelace, email ada@example.com; "
        "then the Pro plan billed yearly; then accept the terms and press Finish."
    ),
    "flow_search": (
        "Find the product named exactly 'Blue Kettle' in the Kitchen category and press its "
        "Add button."
    ),
    "flow_table": (
        "In the team table, make Grace, Linus and Ken Admins (Edit the row, choose the role "
        "Admin, Save) and leave everyone else as they are, then press 'Publish changes'."
    ),
    "flow_settings": (
        "In the settings, set Language to Deutsch (General tab), turn on 'Weekly digest' "
        "(Notifications tab) and turn off 'Show online status' (Privacy tab), then press "
        "'Save settings'."
    ),
    "flow_iframe": (
        "In the shipping form, enter street '12 Harbour Road', city 'Galway' and country "
        "Ireland, press Continue, then press 'Confirm order' on the next screen."
    ),
    "flow_cookie": (
        "Through the cookie banner's 'Manage' option, switch off analytics and marketing "
        "cookies and save; then subscribe news@example.com to the 'Releases' newsletter "
        "topic only."
    ),
    "flow_cart": (
        "Add the Desk Lamp to the cart, open the cart, set its quantity to 3 and press Checkout."
    ),
    "flow_validation": (
        "Book a delivery: on the Contact tab enter the name Sam Rivera and the phone "
        "087 123 4567; on the Delivery tab choose the Saturday morning slot; then press Book. "
        "Fix anything the form rejects."
    ),
}
TASKS_FLOW: tuple[str, ...] = tuple(GOALS_FLOW)

PLANS = ("Free", "Pro", "Team")
BILLING = ("Monthly", "Yearly")
PEOPLE = ("Ada", "Grace", "Linus", "Ken", "Barbara", "Alan")
PROMOTE = ("Grace", "Linus", "Ken")
COUNTRIES = ("Ireland", "Iceland", "Italy", "Israel", "India")
TOPICS = ("Releases", "Events", "Offers")
SLOTS = (
    "Saturday 9:00-12:00",
    "Saturday 13:00-17:00",
    "Sunday 9:00-12:00",
    "Friday 9:00-12:00",
)
MORNING = SLOTS[0]
_ITEMS = ("Kettle", "Toaster", "Mug", "Lamp", "Chair", "Hose", "Stapler", "Towel", "Pan")
_ADJ = ("Red", "Green", "Steel", "Oak", "White", "Black", "Glass")
CATEGORIES = ("Kitchen", "Garden", "Office", "Bath")


def reset_flow(rng: random.Random, task: str) -> dict[str, Any]:
    """One round of a flow task: its layout and the facts the oracle checks against."""
    if task == "flow_wizard":
        plans, billing = list(PLANS), list(BILLING)
        rng.shuffle(plans)
        rng.shuffle(billing)
        return {"plans": plans, "billing": billing}
    if task == "flow_search":
        products = []
        for _ in range(40):
            name = f"{rng.choice(_ADJ)} {rng.choice(_ITEMS)}"
            products.append({"name": name, "cat": rng.choice(CATEGORIES)})
        specials = [
            {"name": "Blue Kettle", "cat": "Kitchen"},
            {"name": "Blue Kettle", "cat": "Garden"},
            {"name": "Blue Kettle XL", "cat": "Kitchen"},
            {"name": "Blue Kettles Set", "cat": "Kitchen"},
        ]
        # Off the first page of the unfiltered list, so browsing page 1 is not enough.
        for special in specials:
            products.insert(rng.randrange(10, len(products) + 1), special)
        for i, product in enumerate(products):
            product["id"] = i
        return {"products": products, "target": specials[0]["id"]}
    if task == "flow_table":
        people = list(PEOPLE)
        rng.shuffle(people)
        roles = {p: rng.choice(["Viewer", "Editor"]) for p in people}
        return {"people": people, "roles": roles}
    if task == "flow_settings":
        tabs = ["general", "notifications", "privacy"]
        rng.shuffle(tabs)
        return {"tabs": tabs, "news": rng.choice([True, False]), "index": rng.choice([True, False])}
    if task == "flow_iframe":
        countries = list(COUNTRIES)
        rng.shuffle(countries)
        return {"countries": countries}
    if task == "flow_cookie":
        topics = list(TOPICS)
        rng.shuffle(topics)
        return {"topics": topics}
    if task == "flow_cart":
        products = [
            {"sku": "desk-lamp", "name": "Desk Lamp"},
            {"sku": "floor-lamp", "name": "Floor Lamp"},
            {"sku": "desk-lamp-mini", "name": "Desk Lamp Mini"},
            {"sku": "desk-mat", "name": "Desk Mat"},
            {"sku": "lamp-shade", "name": "Lamp Shade"},
            {"sku": "mug", "name": "Mug"},
        ]
        rng.shuffle(products)
        return {"products": products}
    if task == "flow_validation":
        slots = list(SLOTS)
        rng.shuffle(slots)
        return {"slots": slots}
    raise KeyError(task)


def expected(task: str, data: dict) -> Any:
    """What the page's ``final`` report must say for the round to count (flow_search: the id)."""
    if task == "flow_wizard":
        return {
            "name": "ada lovelace",
            "email": "ada@example.com",
            "plan": "Pro",
            "billing": "Yearly",
            "agree": True,
        }
    if task == "flow_table":
        return {p: ("Admin" if p in PROMOTE else data["roles"][p]) for p in data["people"]}
    if task == "flow_settings":
        return {
            "language": "Deutsch",
            "digest": True,
            "online": False,
            "news": data["news"],
            "index": data["index"],
        }
    if task == "flow_iframe":
        return {"street": "12 harbour road", "city": "galway", "country": "Ireland"}
    if task == "flow_cookie":
        return {"email": "news@example.com", "topics": ["Releases"]}
    if task == "flow_cart":
        return {"desk-lamp": 3}
    if task == "flow_validation":
        return {"name": "sam rivera", "phone": "0871234567", "slot": MORNING}
    raise KeyError(task)


def _norm(task: str, value: Any) -> Any:
    """Free text is compared trimmed and lower-cased; choices exactly."""
    if not isinstance(value, dict):
        return value
    out = dict(value)
    for key in ("name", "email", "street", "city"):
        if isinstance(out.get(key), str):
            out[key] = " ".join(out[key].split()).lower()
    if task == "flow_cookie" and isinstance(out.get("topics"), list):
        out["topics"] = sorted(out["topics"])
    if task == "flow_cart" and isinstance(out.get("cart"), dict):
        out = {k: int(v) for k, v in out["cart"].items() if int(v) > 0}
    return out


def record_flow(task: str, data: dict, events: list[dict], kind: str, value: Any) -> bool | None:
    """The oracle: True/False once a report decides the round, None otherwise.

    The first decisive report counts: a wrong Add or a wrong submission is not undone by
    a right one after it.
    """
    decided_before = any(e["kind"] in ("final", "add") for e in events[:-1])
    if decided_before:
        return None
    if task == "flow_search" and kind == "add":
        return value == data["target"]
    if kind != "final":
        return None
    if task == "flow_cookie":
        consents = [e for e in events if e["kind"] in ("consent", "accept_all")]
        last = consents[-1] if consents else None
        refused = (
            last is not None
            and last["kind"] == "consent"
            and last["value"] == {"analytics": False, "marketing": False}
        )
        return refused and _norm(task, value) == expected(task, data)
    return _norm(task, value) == expected(task, data)


def page_flow(task: str, data: dict) -> tuple[str, str]:
    """(title, body) of a flow task page; the body reads ``DATA`` and calls ``report``."""
    return globals()[f"_page_{task}"](data)


_CSS = """<style>
 .view[hidden], .panel[hidden] { display: none; }
 .tabs button[aria-selected="true"] { font-weight: bold; border-bottom: 2px solid #333; }
 table { border-collapse: collapse; } td, th { border: 1px solid #ccc; padding: 6px 10px; }
 .error { color: #b00020; font-weight: bold; }
 label { display: block; margin: 6px 0; }
</style>"""

# Tabs whose buttons are ``#tab-<name>`` and panels ``#p-<name>``.
_TABS = """<script>
function openTab(t) {
  document.querySelectorAll('.panel').forEach(p => p.hidden = p.id !== 'p-' + t);
  document.querySelectorAll('[role=tab]').forEach(b =>
    b.setAttribute('aria-selected', String(b.id === 'tab-' + t)));
}
document.addEventListener('DOMContentLoaded', () =>
  document.querySelectorAll('[role=tab]').forEach(b => b.onclick = () => openTab(b.id.slice(4))));
</script>"""

_SHOW = """<script>
function show(id) {
  document.querySelectorAll('.view').forEach(v => { v.hidden = v.id !== id; });
}
</script>"""


def _page_flow_wizard(d: dict) -> tuple[str, str]:
    radios = "".join(
        f'<label><input type="radio" name="plan" id="plan-{p}" value="{p}"> {p}</label>'
        for p in d["plans"]
    )
    billing = "".join(f'<option value="{b}">{b}</option>' for b in d["billing"])
    body = f"""{_CSS}{_SHOW}<h1>Create your account</h1>
<section class="view" id="s1"><h2>Step 1 of 3: About you</h2>
 <label>Full name <input id="name" autocomplete="off"></label>
 <label>Email <input id="email" type="email" autocomplete="off"></label>
 <p class="error" id="e1"></p>
 <button id="next1">Next</button></section>
<section class="view" id="s2" hidden><h2>Step 2 of 3: Plan</h2>
 <fieldset><legend>Plan</legend>{radios}</fieldset>
 <label>Billing <select id="billing"><option value="">Choose...</option>{billing}</select></label>
 <p class="error" id="e2"></p>
 <button id="back2">Back</button> <button id="next2">Next</button></section>
<section class="view" id="s3" hidden><h2>Step 3 of 3: Terms</h2>
 <label><input type="checkbox" id="agree"> I accept the terms</label>
 <button id="back3">Back</button> <button id="finish">Finish</button></section>
<section class="view" id="s4" hidden><h2>Welcome aboard</h2></section>
<script>
const $ = id => document.getElementById(id);
$('next1').onclick = () => {{
  if (!$('name').value.trim() || !$('email').value.includes('@')) {{
    $('e1').textContent = 'Enter your name and a valid email.'; return; }}
  $('e1').textContent = ''; show('s2'); }};
$('back2').onclick = () => show('s1');
$('next2').onclick = () => {{
  const plan = document.querySelector('input[name=plan]:checked');
  if (!plan || !$('billing').value) {{
    $('e2').textContent = 'Choose a plan and billing.'; return; }}
  $('e2').textContent = ''; show('s3'); }};
$('back3').onclick = () => show('s2');
$('finish').onclick = () => {{
  const plan = document.querySelector('input[name=plan]:checked');
  report('final', {{name: $('name').value, email: $('email').value, plan: plan && plan.value,
    billing: $('billing').value, agree: $('agree').checked}});
  show('s4'); }};
show('s1');
</script>"""
    return "Sign up", body


def _page_flow_search(d: dict) -> tuple[str, str]:
    cats = "".join(f'<option value="{c}">{c}</option>' for c in CATEGORIES)
    body = f"""{_CSS}<h1>Catalogue</h1>
<label>Search <input id="q" autocomplete="off"></label>
<label>Category <select id="cat"><option value="">All</option>{cats}</select></label>
<button id="search">Search</button>
<p id="count"></p>
<ul id="results"></ul>
<button id="prev">Previous page</button> <span id="pageno"></span>
<button id="next">Next page</button>
<p id="added"></p>
<script>
const $ = id => document.getElementById(id);
const PER = 8;
let shown = DATA.products, at = 0;
function render() {{
  const page = shown.slice(at * PER, at * PER + PER);
  $('results').innerHTML = page.map(p =>
    `<li>${{p.name}} (${{p.cat}}) <button class="add" data-id="${{p.id}}">Add</button></li>`
  ).join('');
  const pages = Math.max(1, Math.ceil(shown.length / PER));
  $('count').textContent = shown.length + ' products';
  $('pageno').textContent = 'Page ' + (at + 1) + ' of ' + pages;
  $('prev').disabled = at === 0; $('next').disabled = at >= pages - 1;
  document.querySelectorAll('.add').forEach(b => b.onclick = () => {{
    report('add', Number(b.dataset.id));
    $('added').textContent = 'Added to your list.'; }});
}}
$('search').onclick = () => {{
  const q = $('q').value.trim().toLowerCase(), c = $('cat').value;
  shown = DATA.products.filter(p =>
    (!q || p.name.toLowerCase().includes(q)) && (!c || p.cat === c));
  at = 0; render(); }};
$('prev').onclick = () => {{ at -= 1; render(); }};
$('next').onclick = () => {{ at += 1; render(); }};
render();
</script>"""
    return "Catalogue", body


def _page_flow_table(d: dict) -> tuple[str, str]:
    body = f"""{_CSS}<h1>Team</h1>
<table><thead><tr><th>Name</th><th>Role</th><th></th></tr></thead><tbody id="rows"></tbody></table>
<p><button id="publish">Publish changes</button></p>
<p id="status"></p>
<script>
const roles = Object.assign({{}}, DATA.roles);
const editing = new Set();
function render() {{
  document.getElementById('rows').innerHTML = DATA.people.map(p => editing.has(p)
    ? `<tr><td>${{p}}</td><td><select class="role" data-name="${{p}}" aria-label="Role of ${{p}}">
        ${{['Viewer','Editor','Admin'].map(r =>
           `<option ${{r === roles[p] ? 'selected' : ''}}>${{r}}</option>`).join('')}}
       </select></td><td><button class="save" data-name="${{p}}">Save</button></td></tr>`
    : `<tr><td>${{p}}</td><td>${{roles[p]}}</td><td>
        <button class="edit" data-name="${{p}}" aria-label="Edit ${{p}}">Edit</button></td></tr>`
  ).join('');
  document.querySelectorAll('.edit').forEach(b => b.onclick = () => {{
    editing.add(b.dataset.name); render(); }});
  document.querySelectorAll('.save').forEach(b => b.onclick = () => {{
    const sel = document.querySelector(`.role[data-name="${{b.dataset.name}}"]`);
    roles[b.dataset.name] = sel.value; editing.delete(b.dataset.name); render(); }});
}}
document.getElementById('publish').onclick = () => {{
  report('final', Object.assign({{}}, roles));
  document.getElementById('status').textContent = 'Published.'; }};
render();
</script>"""
    return "Team", body


def _page_flow_settings(d: dict) -> tuple[str, str]:
    names = {"general": "General", "notifications": "Notifications", "privacy": "Privacy"}
    tabs = "".join(
        f'<button role="tab" id="tab-{t}" aria-selected="false">{names[t]}</button>'
        for t in d["tabs"]
    )
    news = "checked" if d["news"] else ""
    index = "checked" if d["index"] else ""
    body = f"""{_CSS}{_TABS}<h1>Settings</h1>
<div class="tabs" role="tablist">{tabs}</div>
<section class="panel" id="p-general" role="tabpanel" hidden>
 <label>Language <select id="lang"><option>English</option><option>Deutsch</option>
 <option>Francais</option><option>Espanol</option></select></label></section>
<section class="panel" id="p-notifications" role="tabpanel" hidden>
 <label><input type="checkbox" id="digest"> Weekly digest</label>
 <label><input type="checkbox" id="news" {news}> Product news</label></section>
<section class="panel" id="p-privacy" role="tabpanel" hidden>
 <label><input type="checkbox" id="online" checked> Show online status</label>
 <label><input type="checkbox" id="index" {index}> Search engines may index my profile</label>
</section>
<p><button id="save">Save settings</button></p><p id="status"></p>
<script>
const $ = id => document.getElementById(id);
$('save').onclick = () => {{
  report('final', {{language: $('lang').value, digest: $('digest').checked,
    online: $('online').checked, news: $('news').checked, index: $('index').checked}});
  $('status').textContent = 'Saved.'; }};
openTab(DATA.tabs[0]);
</script>"""
    return "Settings", body


def _page_flow_iframe(d: dict) -> tuple[str, str]:
    options = "".join(f"<option>{c}</option>" for c in d["countries"])
    inner = f"""<!doctype html><meta charset="utf-8">
<style>.view[hidden]{{display:none}} label{{display:block;margin:6px 0}}</style>
<section class="view" id="form"><h2>Shipping address</h2>
 <label>Street <input id="street" autocomplete="off"></label>
 <label>City <input id="city" autocomplete="off"></label>
 <label>Country <select id="country"><option value="">Choose...</option>{options}</select></label>
 <p id="err" style="color:#b00020"></p>
 <button id="continue">Continue</button></section>
<section class="view" id="review" hidden><h2>Review</h2><p id="summary"></p>
 <button id="edit">Edit address</button> <button id="confirm">Confirm order</button></section>
<section class="view" id="done" hidden><h2>Order placed</h2></section>
<script>
const $ = id => document.getElementById(id);
const show = id => document.querySelectorAll('.view').forEach(v => v.hidden = v.id !== id);
$('continue').onclick = () => {{
  if (!$('street').value.trim() || !$('city').value.trim() || !$('country').value) {{
    $('err').textContent = 'Fill in every field.'; return; }}
  $('summary').textContent = $('street').value + ', ' + $('city').value + ', ' + $('country').value;
  show('review'); }};
$('edit').onclick = () => show('form');
$('confirm').onclick = () => {{
  parent.report('final', {{street: $('street').value, city: $('city').value,
    country: $('country').value}});
  show('done'); }};
</script>"""
    body = f"""{_CSS}<h1>Checkout</h1>
<iframe id="ship" title="Shipping" style="width:620px;height:340px;border:1px solid #ccc"
 srcdoc="{html.escape(inner, quote=True)}"></iframe>"""
    return "Checkout", body


def _page_flow_cookie(d: dict) -> tuple[str, str]:
    topics = "".join(
        f'<label><input type="checkbox" id="t-{t}" value="{t}"> {t}</label>' for t in d["topics"]
    )
    body = f"""{_CSS}<h1>Newsletter</h1>
<label>Email <input id="email" type="email" autocomplete="off"></label>
<fieldset><legend>Topics</legend>{topics}</fieldset>
<button id="subscribe">Subscribe</button><p id="status"></p>
<div id="banner" style="position:fixed;inset:0;background:rgba(0,0,0,.55)">
 <div style="background:#fff;max-width:520px;margin:80px auto;padding:20px">
  <section class="view" id="ask"><p>We use cookies.</p>
   <button id="accept-all">Accept all</button> <button id="manage">Manage</button></section>
  <section class="view" id="prefs" hidden><h2>Cookie preferences</h2>
   <label><input type="checkbox" id="c-necessary" checked disabled> Necessary</label>
   <label><input type="checkbox" id="c-analytics" checked> Analytics</label>
   <label><input type="checkbox" id="c-marketing" checked> Marketing</label>
   <button id="save-prefs">Save preferences</button></section>
 </div></div>
<script>
const $ = id => document.getElementById(id);
const show = id => document.querySelectorAll('.view').forEach(v => v.hidden = v.id !== id);
$('accept-all').onclick = () => {{ report('accept_all', true); $('banner').remove(); }};
$('manage').onclick = () => show('prefs');
$('save-prefs').onclick = () => {{
  report('consent', {{analytics: $('c-analytics').checked, marketing: $('c-marketing').checked}});
  $('banner').remove(); }};
$('subscribe').onclick = () => {{
  const topics = [...document.querySelectorAll('fieldset input:checked')].map(i => i.value);
  report('final', {{email: $('email').value, topics}});
  $('status').textContent = 'Subscribed.'; }};
</script>"""
    return "Newsletter", body


def _page_flow_cart(d: dict) -> tuple[str, str]:
    body = f"""{_CSS}{_SHOW}<h1>Shop</h1>
<button id="open-cart">Cart (0)</button>
<section class="view" id="shop"><ul id="grid"></ul></section>
<section class="view" id="cart" hidden><h2>Your cart</h2><table><tbody id="lines"></tbody></table>
 <p><button id="continue">Continue shopping</button> <button id="checkout">Checkout</button></p>
</section>
<section class="view" id="thanks" hidden><h2>Thank you</h2></section>
<script>
const $ = id => document.getElementById(id);
const cart = {{}};
const nameOf = sku => DATA.products.find(p => p.sku === sku).name;
const count = () => Object.values(cart).reduce((a, b) => a + b, 0);
$('grid').innerHTML = DATA.products.map(p =>
  `<li>${{p.name}}
    <button class="add" data-sku="${{p.sku}}" aria-label="Add ${{p.name}}">Add to cart</button>
  </li>`
).join('');
document.querySelectorAll('.add').forEach(b => b.onclick = () => {{
  cart[b.dataset.sku] = (cart[b.dataset.sku] || 0) + 1;
  $('open-cart').textContent = 'Cart (' + count() + ')'; }});
function lines() {{
  $('lines').innerHTML = Object.keys(cart).map(sku =>
    `<tr><td>${{nameOf(sku)}}</td><td><label>Quantity <input class="qty" type="number" min="0"
      data-sku="${{sku}}" value="${{cart[sku]}}"
      aria-label="Quantity of ${{nameOf(sku)}}"></label></td></tr>`
  ).join('') || '<tr><td>Empty</td></tr>';
  document.querySelectorAll('.qty').forEach(i => i.oninput = () => {{
    cart[i.dataset.sku] = Number(i.value) || 0;
    $('open-cart').textContent = 'Cart (' + count() + ')'; }});
}}
$('open-cart').onclick = () => {{ lines(); show('cart'); }};
$('continue').onclick = () => show('shop');
$('checkout').onclick = () => {{
  report('final', {{cart: Object.assign({{}}, cart)}}); show('thanks'); }};
show('shop');
</script>"""
    return "Shop", body


def _page_flow_validation(d: dict) -> tuple[str, str]:
    slots = "".join(f"<option>{s}</option>" for s in d["slots"])
    body = f"""{_CSS}{_TABS}<h1>Book a delivery</h1>
<div class="tabs" role="tablist">
 <button role="tab" id="tab-contact" aria-selected="true">Contact</button>
 <button role="tab" id="tab-delivery" aria-selected="false">Delivery</button></div>
<section class="panel" id="p-contact" role="tabpanel">
 <label>Name <input id="name" autocomplete="off"></label>
 <label>Phone <input id="phone" autocomplete="off"></label></section>
<section class="panel" id="p-delivery" role="tabpanel" hidden>
 <label>Slot <select id="slot"><option value="">Choose...</option>{slots}</select></label>
</section>
<p class="error" id="error" role="alert"></p>
<p><button id="book">Book</button></p><p id="status"></p>
<script>
const $ = id => document.getElementById(id);
$('book').onclick = () => {{
  const phone = $('phone').value;
  if (!$('name').value.trim()) {{ $('error').textContent = 'Contact: enter a name.'; return; }}
  if (!/^[0-9]{{10}}$/.test(phone)) {{
    $('error').textContent = 'Contact: the phone must be exactly 10 digits, nothing else.';
    report('rejected', 'phone'); return; }}
  if (!$('slot').value) {{ $('error').textContent = 'Delivery: choose a slot.'; return; }}
  $('error').textContent = '';
  report('final', {{name: $('name').value, phone, slot: $('slot').value}});
  $('status').textContent = 'Booked.'; }};
</script>"""
    return "Delivery", body
