"""
Mahakal Bhasma Aarti - Cloud Headless Bot v9 (Waiting Room + Queue Edition)
Runs on GitHub Actions OR Oracle Cloud (no terminal needed)
Config from ENVIRONMENT VARIABLES or config.json
Telegram alerts at every stage with queue progress, screenshots & UPI QR image

NEW FLOW (Dec 2026+):
  - From 07:45 IST, refreshes every 5s until the Waiting Hall opens
    (timer to booking start + "there are N devotees in the waiting hall").
  - Once Waiting Hall opens (~07:50 IST), refreshing STOPS completely; page
    counts down and joins the 08:00 IST queue automatically.
  - Parses & reports waiting hall count and queue position ("785 ahead of you") to Telegram.
  - The instant the booking form opens (5-min turn window), fills all visitors
    and submits WITHOUT refreshing the page.
  - Handles free pass confirmation OR Payment Summary -> Razorpay Show QR -> Telegram.

ENV VARS:
  MAHAKAL_MOBILE          login mobile number
  MAHAKAL_PASSWORD        portal password
  MAHAKAL_VISITORS_JSON   JSON array of visitors
  MAHAKAL_PHOTO_BASE64_1  (optional) base64 of person-1 face photo
  TELEGRAM_BOT_TOKEN      from @BotFather
  TELEGRAM_CHAT_ID        your chat/group id
  BOOKING_DATE            YYYY-MM-DD (tomorrow by default)
  PREP_TIME               HH:MM:SS  (default 07:45:00 — 5s refresh starts)
  WAITING_ROOM_TIME       HH:MM:SS  (default 07:50:00)
  BOOKING_TIME            HH:MM:SS  (default 08:00:00)
  HEADLESS                1 (default) or 0
"""

import base64, json, os, re, shutil, sys, time, traceback
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import requests, urllib3
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

IST = timezone(timedelta(hours=5, minutes=30))
def now_ist(): return datetime.now(IST)

def log(emoji, msg):
    ts = now_ist().strftime('%H:%M:%S')
    print(f'[{ts} IST] {emoji}  {msg}', flush=True)

SCRIPT_DIR = Path(__file__).parent

def _env(key, default=None):
    return os.environ.get(key, default)


# ──────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────
def load_config():
    cfg = {}
    cfg_file = SCRIPT_DIR / 'config.json'
    if cfg_file.exists():
        try:
            cfg = json.loads(cfg_file.read_text(encoding='utf-8'))
        except Exception as e:
            log('WARNING', f'config.json parse error: {e}')

    cfg['mobile']            = _env('MAHAKAL_MOBILE',     cfg.get('mobile', ''))
    cfg['password']          = _env('MAHAKAL_PASSWORD',   cfg.get('password', ''))
    cfg['tg_token']          = _env('TELEGRAM_BOT_TOKEN', cfg.get('tg_token', ''))
    cfg['tg_chat_id']        = _env('TELEGRAM_CHAT_ID',   cfg.get('tg_chat_id', ''))
    cfg['prep_time']         = _env('PREP_TIME',          cfg.get('prep_time', '07:45:00'))
    cfg['waiting_room_time'] = _env('WAITING_ROOM_TIME',  cfg.get('waiting_room_time', '07:50:00'))
    cfg['booking_time']      = _env('BOOKING_TIME',       cfg.get('booking_time', '08:00:00'))
    cfg['booking_date']      = _env('BOOKING_DATE',       cfg.get('booking_date', ''))

    visitors_json = _env('MAHAKAL_VISITORS_JSON', '')
    if visitors_json:
        try:
            cfg['visitors'] = json.loads(visitors_json)
        except Exception as e:
            log('ERROR', f'MAHAKAL_VISITORS_JSON parse error: {e}')
            sys.exit(1)
    elif 'visitors' not in cfg:
        log('ERROR', 'No visitor data found. Set MAHAKAL_VISITORS_JSON or config.json')
        sys.exit(1)

    for i, v in enumerate(cfg['visitors'], 1):
        b64_key = f'MAHAKAL_PHOTO_BASE64_{i}'
        b64 = _env(b64_key, '')
        if b64:
            tmp = SCRIPT_DIR / f'face_photo_{i}.jpg'
            tmp.write_bytes(base64.b64decode(b64))
            v['photo'] = str(tmp)
            log('OK', f'Person {i} photo decoded -> {tmp.name}')
        elif 'photo' in v and not Path(v['photo']).is_absolute():
            v['photo'] = str(SCRIPT_DIR / v['photo'])

    missing = [k for k in ('mobile', 'password', 'tg_token', 'tg_chat_id') if not cfg.get(k)]
    if missing:
        log('ERROR', f'Missing required config: {missing}')
        sys.exit(1)
    return cfg


# ──────────────────────────────────────────────
# TELEGRAM
# ──────────────────────────────────────────────
class Telegram:
    def __init__(self, token, chat_id):
        self.token   = token
        self.chat_id = chat_id
        self.base    = f'https://api.telegram.org/bot{token}'

    def send(self, text):
        try:
            r = requests.post(f'{self.base}/sendMessage',
                json={'chat_id': self.chat_id, 'text': text,
                      'parse_mode': 'HTML', 'disable_web_page_preview': True},
                timeout=10)
            if not r.ok:
                log('WARNING', f'Telegram fail: {r.text[:80]}')
        except Exception as e:
            log('WARNING', f'Telegram error: {e}')

    def send_photo(self, img_bytes_or_path, caption=''):
        try:
            if isinstance(img_bytes_or_path, (str, Path)):
                with open(img_bytes_or_path, 'rb') as fh:
                    files = {'photo': fh}
                    r = requests.post(f'{self.base}/sendPhoto',
                        data={'chat_id': self.chat_id, 'caption': caption[:1024], 'parse_mode': 'HTML'},
                        files=files, timeout=20)
            else:
                files = {'photo': ('screenshot.png', img_bytes_or_path, 'image/png')}
                r = requests.post(f'{self.base}/sendPhoto',
                    data={'chat_id': self.chat_id, 'caption': caption[:1024], 'parse_mode': 'HTML'},
                    files=files, timeout=20)
            if not r.ok:
                log('WARNING', f'Telegram photo fail: {r.text[:80]}')
        except Exception as e:
            log('WARNING', f'Telegram photo error: {e}')

    def screenshot_and_send(self, driver, caption=''):
        try:
            png = driver.get_screenshot_as_png()
            self.send_photo(BytesIO(png), caption)
        except Exception as e:
            log('WARNING', f'Screenshot send error: {e}')


# ──────────────────────────────────────────────
# BROWSER
# ──────────────────────────────────────────────
KEEP_VISIBLE_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(document, 'hidden', { get: () => false });
Object.defineProperty(document, 'webkitHidden', { get: () => false });
Object.defineProperty(document, 'visibilityState', { get: () => 'visible' });
try { document.hasFocus = () => true; } catch (e) {}
"""

def create_driver():
    opt = Options()
    if os.environ.get('HEADLESS', '1') != '0':
        opt.add_argument('--headless=new')
    opt.add_argument('--no-sandbox')
    opt.add_argument('--disable-dev-shm-usage')
    opt.add_argument('--disable-gpu')
    opt.add_argument('--window-size=1400,900')
    opt.add_argument('--disable-blink-features=AutomationControlled')
    opt.add_argument('--ignore-certificate-errors')
    opt.add_argument('--ignore-ssl-errors=yes')
    opt.add_argument('--allow-insecure-localhost')
    opt.add_argument('--disable-extensions')
    # Prevent Chrome from throttling timers or marking the queue page occluded/hidden
    opt.add_argument('--disable-background-timer-throttling')
    opt.add_argument('--disable-backgrounding-occluded-windows')
    opt.add_argument('--disable-renderer-backgrounding')
    opt.add_argument('--disable-features=CalculateNativeWinOcclusion')
    opt.add_argument('--lang=en-US,en;q=0.9')
    opt.add_argument('--user-agent=Mozilla/5.0 (X11; Linux x86_64) '
                     'AppleWebKit/537.36 (KHTML, like Gecko) '
                     'Chrome/126.0.0.0 Safari/537.36')
    opt.add_experimental_option('excludeSwitches', ['enable-automation'])
    opt.add_experimental_option('useAutomationExtension', False)
    opt.set_capability('unhandledPromptBehavior', 'accept')
    opt.page_load_strategy = 'eager'

    # Auto-detect binary location across different Linux distributions / ARM / AMD
    for cand in ['google-chrome-stable', 'google-chrome', 'chromium-browser', 'chromium']:
        p = shutil.which(cand)
        if p:
            opt.binary_location = p
            break

    driver = webdriver.Chrome(options=opt)
    driver.set_page_load_timeout(20)
    try:
        driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': KEEP_VISIBLE_JS})
    except Exception:
        driver.execute_script(KEEP_VISIBLE_JS)
    return driver


# ──────────────────────────────────────────────
# CONSTANTS
# ──────────────────────────────────────────────
SITE_HOST        = 'shrimahakaleshwar.mp.gov.in'
LOGIN_URL        = 'https://shrimahakaleshwar.mp.gov.in/services/login'
BHASMA_URL       = 'https://shrimahakaleshwar.mp.gov.in/services/bhasmaarti'
REFRESH_INTERVAL = 5.0      # seconds between refreshes from 7:45 until waiting hall opens
POLL_INTERVAL    = 0.5      # passive DOM poll interval once waiting hall / queue is open
SUBMIT_CLICKS    = 10       # Continue clicks per attempt inside the 5-min form turn
PAYMENT_CLICKS   = 8        # "Proceed To Payment" clicks
MAX_BOOKING_MIN  = 90       # total time budget across waiting hall + queue + form


# ──────────────────────────────────────────────
# ELEMENT HELPERS
# ──────────────────────────────────────────────
def find_el(driver, xpaths, timeout=4):
    end = time.time() + timeout
    while True:
        for x in xpaths:
            try:
                el = driver.find_element(By.XPATH, x)
                if el.is_displayed():
                    return el
            except Exception:
                pass
        if time.time() >= end:
            return None
        time.sleep(0.25)

def click_el(driver, xpaths, timeout=4):
    el = find_el(driver, xpaths, timeout)
    if el:
        try:
            driver.execute_script('arguments[0].scrollIntoView({block:"center"});', el)
            time.sleep(0.1); el.click(); return True
        except Exception:
            try: driver.execute_script('arguments[0].click();', el); return True
            except Exception: pass
    return False

def fill_el(driver, xpaths, value, timeout=4):
    el = find_el(driver, xpaths, timeout)
    if el:
        try: el.clear(); el.send_keys(str(value)); return True
        except Exception: pass
        try:
            driver.execute_script(
                'arguments[0].value=arguments[1];'
                'arguments[0].dispatchEvent(new Event("input",{bubbles:true}));'
                'arguments[0].dispatchEvent(new Event("change",{bubbles:true}));',
                el, str(value))
            return True
        except Exception: pass
    return False

def body_text(driver):
    try:
        return driver.execute_script(
            'return ((document.body&&document.body.innerText)||"").toLowerCase();') or ''
    except Exception: return ''


# ──────────────────────────────────────────────
# LOGIN
# ──────────────────────────────────────────────
PW_XPATHS = [
    '//input[@type="password"]', '//input[@name="password"]',
    '//input[@id="password"]',   '//input[contains(@placeholder,"assword")]',
]
NEXT_XPATHS = [
    '//button[contains(.,"Continue")]', '//button[contains(.,"Next")]',
    '//button[@type="submit"]',         '//input[@type="submit"]',
]
LOGIN_BTN_XPATHS = [
    '//button[normalize-space()="Login"]', '//button[contains(.,"Login")]',
    '//button[contains(.,"Log in")]',      '//button[contains(.,"Submit")]',
    '//button[contains(.,"Verify")]',      '//input[@value="Login"]',
    '//input[@type="submit"]',             '//button[@type="submit"]',
]
MOBILE_XPATHS = [
    '//input[@placeholder="Enter your mobile number"]',
    '//input[contains(@placeholder,"mobile")]',
    '//input[contains(@placeholder,"Mobile")]',
    '//input[@type="tel"]', '//input[@name="mobile"]', '//input[@id="mobile"]',
]

def do_login(driver, cfg, tg):
    log('LOGIN', 'Opening login page...')
    try: driver.get(LOGIN_URL)
    except TimeoutException: pass
    time.sleep(2)

    if not fill_el(driver, MOBILE_XPATHS, cfg['mobile'], timeout=6):
        log('WARNING', 'Mobile field not found')
    else:
        log('OK', f"Mobile entered: {cfg['mobile']}")

    time.sleep(0.5)
    if not find_el(driver, PW_XPATHS, timeout=1.5):
        if click_el(driver, NEXT_XPATHS, timeout=3):
            log('OK', 'Clicked Next for password step')
        if not find_el(driver, PW_XPATHS, timeout=6):
            click_el(driver, [
                '//*[self::button or self::a or self::span]'
                '[contains(.,"with Password") or contains(.,"Use Password")]'
            ], timeout=2)

    if fill_el(driver, PW_XPATHS, cfg['password'], timeout=8):
        log('OK', 'Password entered')
    else:
        log('ERROR', 'Password field not found')
        tg.send('ERROR: Login failed - password field not found!')
        return False

    time.sleep(0.3)
    if not click_el(driver, LOGIN_BTN_XPATHS, timeout=5):
        log('ERROR', 'Login button not found'); return False

    for _ in range(30):
        time.sleep(0.5)
        if not find_el(driver, PW_XPATHS, timeout=0): break

    t = body_text(driver)
    if any(w in t for w in ['invalid password','incorrect','wrong password',
                              'invalid credentials','not registered']):
        log('ERROR', 'Login rejected')
        tg.send('ERROR: Login rejected! Wrong mobile or password?')
        return False
    if find_el(driver, PW_XPATHS, timeout=0.5):
        log('ERROR', 'Still on login page'); return False

    log('OK', 'LOGIN SUCCESSFUL')
    tg.send('Logged in successfully. Opening Tatkal waiting room page...')
    return True


# ──────────────────────────────────────────────
# FIELD SCANNER
# ──────────────────────────────────────────────
JS_FIELDS = r"""
function visible(e){
  const r=e.getBoundingClientRect(),s=getComputedStyle(e);
  return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';
}
function cnt(n){return n.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]),select,textarea').length;}
function clean(n){
  const c=n.cloneNode(true);
  c.querySelectorAll('select,option,script,style,textarea').forEach(x=>x.remove());
  return (c.innerText||c.textContent||'').replace(/\s+/g,' ').trim().toLowerCase();
}
const out=[];
document.querySelectorAll('input,select,textarea').forEach(e=>{
  const t=(e.type||'').toLowerCase();
  if(['hidden','submit','button','checkbox','radio','image','reset'].includes(t)) return;
  if(t!=='file'&&!visible(e)) return;
  const attrs=[e.name,e.id,e.placeholder,e.getAttribute('aria-label'),e.getAttribute('formcontrolname')]
    .filter(Boolean).join(' ').toLowerCase();
  let lab='';
  if(e.id){try{const l=document.querySelector('label[for="'+CSS.escape(e.id)+'"]');if(l)lab=l.innerText.toLowerCase();}catch(x){}}
  let box='',p=e.parentElement;
  while(p&&p!==document.body&&cnt(p)===1){box=clean(p);p=p.parentElement;}
  out.push({el:e,tag:e.tagName.toLowerCase(),type:t,ctx:(attrs+' '+lab+' '+box).trim()});
});
return out;
"""

JS_SET = r"""
const e=arguments[0],v=arguments[1];
const proto=e.tagName==='SELECT'?HTMLSelectElement.prototype:HTMLInputElement.prototype;
Object.getOwnPropertyDescriptor(proto,'value').set.call(e,v);
e.dispatchEvent(new Event('input',{bubbles:true}));
e.dispatchEvent(new Event('change',{bubbles:true}));
"""

def _norm(s):
    return re.sub(r'[^a-z0-9]', '', (s or '').lower()).replace('aadhar','aadhaar')

def scan_fields(driver):
    try: return driver.execute_script(JS_FIELDS) or []
    except Exception: return []

def layout(driver, n):
    raw = scan_fields(driver)
    persons = None
    names, files, rels, idts, idns = [], [], [], [], []
    for f in raw:
        c, tag, typ = f['ctx'], f['tag'], f['type']
        if typ == 'file': files.append(f['el'])
        elif 'person' in c and persons is None: persons = f['el']
        elif 'relation' in c: rels.append(f['el'])
        elif ('proof' in c and 'type' in c) or 'idtype' in c \
             or 'id type' in c or 'id_type' in c: idts.append(f['el'])
        elif ('proof' in c and ('number' in c or 'no' in c)) \
             or 'idnumber' in c or 'id number' in c or 'id_number' in c: idns.append(f['el'])
        elif 'name' in c: names.append(f['el'])
    if not (names and rels and idts and idns):
        fields = [f for f in raw if f['type'] != 'file']
        if len(fields) % 4 == 1:
            persons = fields[0]['el']; fields = fields[1:]
        names = [f['el'] for f in fields[0::4]]
        rels  = [f['el'] for f in fields[1::4]]
        idts  = [f['el'] for f in fields[2::4]]
        idns  = [f['el'] for f in fields[3::4]]
    blocks = []
    for i in range(min(len(names), len(rels), len(idts), len(idns))):
        blocks.append(dict(name=names[i], rel=rels[i], idt=idts[i], idn=idns[i],
                           file=files[i] if i < len(files) else None))
    return persons, blocks

def set_text(driver, el, value):
    value = str(value)
    try:
        driver.execute_script('arguments[0].scrollIntoView({block:"center"});', el)
        el.click(); el.send_keys(Keys.CONTROL, 'a'); el.send_keys(Keys.DELETE)
        el.send_keys(value)
    except Exception: pass
    try:
        if (el.get_attribute('value') or '') != value:
            driver.execute_script(JS_SET, el, value)
        return (el.get_attribute('value') or '') == value
    except Exception: return False

def set_select(driver, el, wanted):
    if el.tag_name.lower() != 'select': return set_text(driver, el, wanted)
    try:
        opts = el.find_elements(By.TAG_NAME, 'option')
        w = _norm(wanted); idx = None
        for i, o in enumerate(opts):
            if _norm(o.text) == w: idx = i; break
        if idx is None:
            for i, o in enumerate(opts):
                t = _norm(o.text)
                if t and t != 'select' and (w in t or t in w): idx = i; break
        if idx is None:
            log('WARNING', f'Option "{wanted}" not found'); return False
        driver.execute_script('arguments[0].scrollIntoView({block:"center"});', el)
        try: Select(el).select_by_index(idx)
        except Exception: driver.execute_script(JS_SET, el, opts[idx].get_attribute('value'))
        return True
    except Exception as e:
        log('WARNING', f'Dropdown error: {e}'); return False

def upload_face(driver, el, path):
    if not path or not Path(path).is_file():
        log('WARNING', f'Photo not found: {path}'); return False
    try:
        driver.execute_script(
            'const e=arguments[0];e.removeAttribute("hidden");'
            'e.style.cssText+=";display:block!important;visibility:visible!important;'
            'opacity:1!important;position:static!important;'
            'width:auto!important;height:auto!important;";', el)
        el.send_keys(str(Path(path).resolve()))
        time.sleep(1.5)
        click_el(driver, [
            '//*[@role="dialog" or contains(@class,"modal")]'
            '//button[normalize-space()="Crop" or normalize-space()="Done" '
            'or normalize-space()="Save" or normalize-space()="OK" '
            'or normalize-space()="Confirm" or normalize-space()="Use Photo"]',
        ], timeout=2)
        return True
    except Exception as e:
        log('WARNING', f'Face upload error: {e}'); return False

def fill_visitors(driver, visitors, tg):
    n = len(visitors)
    log('FORM', f'Filling form for {n} person(s)...')
    persons, blocks = layout(driver, n)
    if persons is not None:
        cur = (persons.get_attribute('value') or '').strip()
        if cur != str(n):
            set_select(driver, persons, str(n))
            end = time.time() + 6
            while time.time() < end:
                time.sleep(0.4); persons, blocks = layout(driver, n)
                if len(blocks) >= n: break

    # Extra visitor blocks may need an "Add" button
    tries = 0
    while len(blocks) < n and tries < n:
        tries += 1
        if not click_el(driver, ['//button[contains(.,"Add") and not(contains(.,"Address"))]'], timeout=1):
            break
        time.sleep(0.6)
        persons, blocks = layout(driver, n)

    if len(blocks) < n:
        log('WARNING', f'Only {len(blocks)}/{n} visitor blocks found')
    ok_all = True
    for i, v in enumerate(visitors[:len(blocks)]):
        b = blocks[i]
        ok_name = set_text(driver, b['name'], v['name'])
        ok_img  = upload_face(driver, b['file'], v.get('photo','')) if b['file'] else False
        ok_rel  = set_select(driver, b['rel'], v.get('relationship', 'Self'))
        ok_idt  = set_select(driver, b['idt'], v.get('id_type', 'Aadhaar Card'))
        ok_idn  = set_text(driver, b['idn'], v.get('id_number', ''))
        if not all([ok_name, ok_img, ok_rel, ok_idt, ok_idn]): ok_all = False
        log('OK' if all([ok_name, ok_img, ok_rel, ok_idt, ok_idn]) else 'WARNING',
            f'Person {i+1}: name={ok_name} photo={ok_img} rel={ok_rel} idType={ok_idt} idNo={ok_idn}')
    return ok_all and len(blocks) >= n

def form_still_filled(driver, visitors):
    try:
        _, blocks = layout(driver, len(visitors))
        return bool(blocks) and \
               (blocks[0]['name'].get_attribute('value') or '').strip() == visitors[0]['name']
    except Exception: return False


# ──────────────────────────────────────────────
# PAGE STATE & QUEUE DETECTION
# ──────────────────────────────────────────────
def is_login_page(driver):
    try:
        if '/login' in driver.current_url.lower(): return True
    except Exception: pass
    return bool(find_el(driver, PW_XPATHS, timeout=0))

def queue_ahead_count(t):
    m = re.search(r'(\d+)\s+ahead\s+of\s+you', t)
    return int(m.group(1)) if m else None

def waiting_hall_count(t):
    m = re.search(r'(\d+)\s+(?:numbers?\s+of\s+)?devotees?\s+in\s+(?:the\s+)?waiting', t)
    if not m:
        m = re.search(r'there\s+are\s+(\d+)\s+(?:numbers?\s+of\s+)?devotees?', t)
    return int(m.group(1)) if m else None

def in_queue(t):
    """
    True when the page actively shows either:
      - Waiting Hall (7:50-8:00): timer + 'there are N devotees in the waiting hall'
      - Queue (8:00+): 'You are in the queue' / 'N ahead of you'
    Excludes static instruction text ('the waiting room opens at 7:50 am', etc.).
    """
    if 'you are in the queue' in t:
        return True
    if queue_ahead_count(t) is not None:
        return True
    if 'waiting hall' in t or waiting_hall_count(t) is not None:
        return True
    if re.search(r'booking\s+will\s+start\s+in\s+\d', t):
        return True
    if any(p in t for p in [
        'you are in the waiting room',
        'you have joined the waiting room',
        'joined waiting room',
        'waiting for your turn',
    ]):
        return True
    return False

def form_open(driver, t=None):
    t = t if t is not None else body_text(driver)
    if in_queue(t):
        return False
    if 'add visitor details' not in t and 'number of persons' not in t and 'visitor details' not in t:
        return False
    fields = [f for f in scan_fields(driver) if f['type'] != 'file']
    return len(fields) >= 2

def on_gateway(driver, t):
    try:
        u = urlparse(driver.current_url)
        if u.scheme in ('http','https') and SITE_HOST not in u.netloc.lower(): return True
    except Exception: pass
    return any(k in t for k in ['netbanking','convenience fee','razorpay',
                                  'payu','ccavenue','billdesk','payment options'])

def is_summary_page(t):
    return any(k in t for k in ['proceed to payment', 'payment status', 'payment mode', 'make payment'])

def is_free_confirmed(t):
    # Summary check must run before this so "registration no" on unpaid summary doesn't false-trigger
    return any(k in t for k in ['booking confirmed', 'payment successful',
                                  'transaction successful', 'booking id',
                                  'your booking is confirmed', 'pass generated'])

def flow_state(driver):
    t = body_text(driver)
    if on_gateway(driver, t):        return 'gateway'
    if is_summary_page(t):           return 'summary'
    if is_free_confirmed(t):         return 'success'
    if is_login_page(driver):        return 'login'
    if form_open(driver, t):         return 'form'
    if in_queue(t):                  return 'queue'
    return 'other'

def safe_get(driver, url):
    try: driver.get(url)
    except TimeoutException: pass
    except Exception as e: log('WARNING', f'Nav error: {e}')

def refresh_page(driver):
    try:
        if 'bhasmaarti' in driver.current_url.lower(): driver.refresh()
        else: safe_get(driver, BHASMA_URL)
    except Exception: safe_get(driver, BHASMA_URL)

def dismiss_popups(driver):
    click_el(driver, [
        '//button[contains(@class,"swal2-confirm")]',
        '//*[@role="dialog"]//button[normalize-space()="OK" '
        'or normalize-space()="Ok" or normalize-space()="Close" '
        'or normalize-space()="Okay"]',
        '//button[@aria-label="Close" or @aria-label="close"]',
    ], timeout=0.3)

def maybe_rejoin_queue(driver, t):
    """If time expired or a Rejoin/Join Queue button appears, click it without full refresh."""
    if 'time' in t and ('expired' in t or 'ran out' in t or 'rejoin' in t or 'join the queue' in t):
        return click_el(driver, [
            '//button[contains(translate(.,"JOINQUE","joinque"),"join")]',
            '//a[contains(translate(.,"JOINQUE","joinque"),"join")]',
        ], timeout=1)
    return False


# ──────────────────────────────────────────────
# WAITING HALL ENTRY (5s refresh from 7:45) + PASSIVE QUEUE MONITOR
# ──────────────────────────────────────────────
def wait_for_form(driver, cfg, tg, max_sec=None):
    """
    Phase 1 (7:45 until waiting hall opens): Refresh every 5s until the page
    shows the timer / devotees in the waiting hall (or queue/form).
    Phase 2 (waiting hall open -> 8:00 queue -> form): STOP refreshing completely!
    Keep /services/bhasmaarti open and active; the form opens by itself on turn.
    """
    log('REFRESH', f'Monitoring Tatkal page (refreshing every {REFRESH_INTERVAL:.0f}s until waiting hall opens)...')
    start = time.time()
    relogins = 0
    notified_hall = False
    notified_queue = False
    notified_soldout = False
    last_ahead = None
    last_tg_ahead_ts = 0
    last_hb_ts = time.time()
    last_reload_ts = 0

    while max_sec is None or (time.time() - start) < max_sec:
        elapsed = int(time.time() - start)
        try:
            driver.current_window_handle
        except Exception:
            raise RuntimeError('Browser window closed')

        t = body_text(driver)

        # 1. Form is open -> STOP waiting immediately and fill!
        if form_open(driver, t):
            print()
            log('OK', f'YOUR TURN — FORM OPENED! ({elapsed}s)')
            tg.send('YOUR TURN! Booking form is now OPEN (5-min window). Filling details...')
            return True

        # 2. Logged out -> log back in and re-open Tatkal page
        if is_login_page(driver):
            relogins += 1
            print()
            log('WARNING', f'Redirected to login #{relogins}')
            if relogins > 3:
                tg.send('WARNING: Multiple re-logins! Check credentials!')
            do_login(driver, cfg, tg)
            safe_get(driver, BHASMA_URL)
            time.sleep(2)
            continue

        # 3. Drifted away from bhasmaarti page -> go back
        try:
            if 'bhasmaarti' not in driver.current_url.lower():
                safe_get(driver, BHASMA_URL)
                time.sleep(2)
                continue
        except Exception:
            pass

        # 4. Waiting hall (7:50-8:00) OR Queue (8:00+) is active -> NEVER refresh!
        ahead = queue_ahead_count(t)
        hall_n = waiting_hall_count(t)
        if in_queue(t):
            is_queue_stage = ('you are in the queue' in t) or (ahead is not None)
            if is_queue_stage:
                if not notified_queue:
                    msg = f'Queue started! ({ahead} ahead of you)' if ahead is not None else 'Queue started!'
                    log('QUEUE', msg)
                    tg.send(f'{msg}\nRefreshing stopped — keeping page open until our turn...')
                    notified_queue = True
                    last_ahead = ahead
                    last_tg_ahead_ts = time.time()
                elif ahead is not None and ahead != last_ahead:
                    if (last_ahead is None or (last_ahead - ahead) >= 100 or
                            (ahead <= 50 and (time.time() - last_tg_ahead_ts) >= 20) or
                            (time.time() - last_tg_ahead_ts) >= 120):
                        log('QUEUE', f'Queue progress: {ahead} ahead of you')
                        tg.send(f'Queue update: {ahead} ahead of you')
                        last_tg_ahead_ts = time.time()
                    last_ahead = ahead
            else:
                if not notified_hall:
                    msg = (f'Waiting hall open! ({hall_n} devotees in waiting hall)'
                           if hall_n is not None else 'Waiting hall open!')
                    log('HALL', f'{msg} — stopped refreshing, waiting for 08:00 IST queue...')
                    tg.send(f'{msg}\nRefreshing stopped. Waiting for 08:00 IST queue...')
                    notified_hall = True

            if time.time() - last_hb_ts >= 180:
                tg.send(f'Still waiting in waiting hall / queue ({elapsed//60}m elapsed)...')
                last_hb_ts = time.time()

            status = (f'{ahead} ahead of you' if ahead is not None
                      else (f'waiting hall ({hall_n} devotees)' if hall_n is not None else 'waiting hall / queue'))
            print(f'\r  ⏳ [{elapsed:>4}s] {status} (no refresh)      ', end='', flush=True)
            time.sleep(POLL_INTERVAL)
            continue

        # 5. Rejoin queue if turn timed out and a join button appeared
        if maybe_rejoin_queue(driver, t):
            log('QUEUE', 'Clicked Rejoin Queue button')
            tg.send('Turn expired — rejoined queue automatically.')
            time.sleep(2)
            continue

        # 6. Explicit sold-out / closed messages
        soldout_phrases = [
            'quota full', 'all seats are booked', 'no seats available',
            'tatkal booking closed', 'booking closed for today', 'daily limit exceeded'
        ]
        sold_hit = next((p for p in soldout_phrases if p in t), None)
        if sold_hit and not notified_soldout:
            tg.send(f'Portal shows "{sold_hit}". Still checking...')
            notified_soldout = True

        # 7. Not in waiting hall / queue yet -> refresh every 5 seconds until waiting hall opens
        if (time.time() - last_reload_ts) >= REFRESH_INTERVAL:
            print(f'\r  🔄 [{elapsed:>4}s] Waiting hall not open yet — refreshing every {REFRESH_INTERVAL:.0f}s...      ',
                  end='', flush=True)
            refresh_page(driver)
            last_reload_ts = time.time()
            time.sleep(1.5)
            continue

        time.sleep(POLL_INTERVAL)

    print()
    return False


# ──────────────────────────────────────────────
# SUBMIT (NO REFRESH ON FORM!)
# ──────────────────────────────────────────────
CONTINUE_XPATHS = [
    '//button[normalize-space()="Continue"]', '//button[contains(.,"Continue")]',
    '//button[normalize-space()="Next"]',      '//button[contains(.,"Submit")]',
    '//input[@type="submit"]',                 '//button[@type="submit"]',
]
PAYMENT_XPATHS = [
    '//button[contains(translate(.,"PROCEDTAYMN","procedtaymn"),"proceed to payment")]',
    '//a[contains(translate(.,"PROCEDTAYMN","procedtaymn"),"proceed to payment")]',
    '//button[contains(translate(.,"PROCEDTAYMN","procedtaymn"),"proceed")]',
]
JS_ALERTS = r"""
const sel=['.swal2-popup','[role=alert]','.toast','.toast-message','.Toastify__toast',
           '.alert','.invalid-feedback','.text-danger','.mat-error','.error','.modal.show'];
const out=[];
sel.forEach(s=>document.querySelectorAll(s).forEach(e=>{
  const r=e.getBoundingClientRect();
  if(r.width>0&&r.height>0){const t=(e.innerText||'').trim().replace(/\s+/g,' ');if(t)out.push(t.slice(0,120));}
}));
return out.slice(0,3);
"""

def submit_with_retries(driver, visitors, tg):
    """Click Continue without EVER refreshing the open form (5-min turn)."""
    for i in range(1, SUBMIT_CLICKS + 1):
        st = flow_state(driver)
        if st in ('summary', 'gateway', 'success', 'login', 'queue'):
            return st
        if i > 1 and st == 'form' and not form_still_filled(driver, visitors):
            log('REFILL', 'Fields cleared - refilling without refreshing...')
            fill_visitors(driver, visitors, tg)
        if click_el(driver, CONTINUE_XPATHS, timeout=2):
            log('CLICK', f'Continue clicked ({i}/{SUBMIT_CLICKS})')
        else:
            log('WARNING', f'Continue not found ({i}/{SUBMIT_CLICKS})')

        # Wait up to 7.5s for transition (free pass confirmation OR summary OR gateway)
        for _ in range(25):
            time.sleep(0.3)
            st = flow_state(driver)
            if st in ('summary', 'gateway', 'success', 'login', 'queue'):
                return st

        try:
            msgs = driver.execute_script(JS_ALERTS)
            if msgs:
                log('ALERT', f'Page says: {" | ".join(msgs)}')
                combined = ' '.join(msgs).lower()
                if any(p in combined for p in ['daily limit', 'quota full', 'all seats', 'no seats']):
                    tg.send(f'Slot error: {msgs[0]}')
                    return 'slot_error'
        except Exception:
            pass
        dismiss_popups(driver)
    return flow_state(driver)

def go_to_payment(driver, tg):
    for i in range(1, PAYMENT_CLICKS + 1):
        st = flow_state(driver)
        if st in ('gateway', 'success'): return st
        if click_el(driver, PAYMENT_XPATHS, timeout=2):
            log('CLICK', f'Proceed To Payment clicked ({i}/{PAYMENT_CLICKS})')
        for _ in range(16):
            time.sleep(0.3)
            st = flow_state(driver)
            if st in ('gateway', 'success'): return st
        dismiss_popups(driver)
    return 'summary'


# ──────────────────────────────────────────────
# BOOKING LOOP
# ──────────────────────────────────────────────
def booking_loop(driver, cfg, visitors, tg):
    deadline = time.time() + MAX_BOOKING_MIN * 60
    cycle = 0
    while time.time() < deadline:
        cycle += 1
        log('CYCLE', f'Booking cycle #{cycle}')
        remaining = max(10, deadline - time.time())
        if not wait_for_form(driver, cfg, tg, max_sec=remaining):
            tg.send('Time limit reached without booking completing.')
            return 'timeout'

        # Fill form & retry Continue within the 5-min window WITHOUT refreshing the form!
        form_deadline = min(deadline, time.time() + 290)
        st = 'form'
        while time.time() < form_deadline:
            if not form_still_filled(driver, visitors):
                ok = fill_visitors(driver, visitors, tg)
                if not ok:
                    tg.send('WARNING: Could not fill all fields — check screenshot.')
                    tg.screenshot_and_send(driver, 'Form fill issue')

            st = submit_with_retries(driver, visitors, tg)
            if st == 'summary':
                log('SUMMARY', 'Summary page - clicking Proceed To Payment...')
                tg.screenshot_and_send(driver, 'Booking Summary - proceeding to payment...')
                st = go_to_payment(driver, tg)
            if st in ('success', 'gateway'):
                return st
            if st in ('login', 'queue', 'slot_error', 'other'):
                break
            # Still on 'form' -> pause briefly and try Continue again (DO NOT refresh!)
            time.sleep(1.5)

        if st == 'login':
            log('WARNING', 'Logged out - re-logging in...')
            do_login(driver, cfg, tg)
            safe_get(driver, BHASMA_URL)
        elif st == 'queue':
            log('QUEUE', 'Returned to queue — waiting for next turn (no refresh)...')
            tg.send('Returned to queue — staying on page for next turn.')
        else:
            log('RETRY', f'State={st}; checking Tatkal page...')
            if not form_open(driver):
                refresh_page(driver)
            time.sleep(1.5)

    tg.send(f'Booking loop timed out after {MAX_BOOKING_MIN} minutes.')
    return 'timeout'


# ──────────────────────────────────────────────
# PAYMENT HANDLER (Razorpay QR -> Telegram)
# ──────────────────────────────────────────────
def handle_payment(driver, tg):
    log('PAYMENT', 'Payment gateway open - looking for QR...')
    tg.screenshot_and_send(driver, 'PAYMENT GATEWAY OPENED!')

    show_qr_clicked = click_el(driver, [
        '//button[contains(translate(.,"SHOWQR","showqr"),"show qr")]',
        '//div[contains(translate(.,"SHOWQR","showqr"),"show qr")]',
        '//span[contains(translate(.,"SHOWQR","showqr"),"show qr")]',
        '//*[contains(@class,"qr")]//button',
        '//*[contains(text(),"Show QR")]',
        '//*[contains(text(),"QR")]//button',
    ], timeout=6)

    if show_qr_clicked:
        log('OK', 'Clicked Show QR'); time.sleep(2.5)
    else:
        log('WARNING', 'Show QR button not found - taking full screenshot anyway')

    time.sleep(1)
    tg.screenshot_and_send(driver,
        'SCAN THIS QR TO PAY!\n'
        'Complete payment within the timer window.\n'
        'After paying, booking is confirmed automatically.')

    try:
        qr_img_el = find_el(driver, [
            '//img[contains(@src,"qr") or contains(@alt,"qr") or contains(@class,"qr")]',
            '//canvas[contains(@class,"qr")]',
            '//*[@id="qr-canvas"]',
        ], timeout=3)
        if qr_img_el:
            png = qr_img_el.screenshot_as_png
            tg.send_photo(BytesIO(png), 'QR Code (cropped) - scan with any UPI app')
    except Exception as e:
        log('WARNING', f'QR element crop: {e}')

    amount = '200'
    try:
        for el in driver.find_elements(By.XPATH,
                '//*[contains(text(),"200") or contains(text(),"Rs")]'):
            m = re.search(r'(\d{3,5})', el.text)
            if m: amount = m.group(1); break
    except Exception: pass

    tg.send(
        f'Amount: Rs {amount} + convenience fee\n\n'
        'Pay steps:\n'
        '1. Open PhonePe / GPay / Paytm\n'
        '2. Scan the QR in the screenshot above\n'
        '3. Confirm with your UPI PIN\n'
        '4. Booking confirmed automatically!')

    log('WAIT', 'Waiting for payment confirmation up to 12 min...')
    for tick in range(144):  # 144 x 5s = 12 min
        time.sleep(5)
        t = body_text(driver)
        if any(w in t for w in ['success','confirmed','receipt','thank you',
                                  'booking id','transaction successful']):
            log('OK', 'Payment confirmed!')
            tg.screenshot_and_send(driver, 'PAYMENT CONFIRMED! JAI MAHAKAL!')
            return 'success'
        if any(w in t for w in ['failed','declined','failure','cancelled']):
            log('ERROR', 'Payment failed/cancelled')
            tg.send('Payment failed or cancelled. Please rebook manually.')
            return 'failed'
        if tick > 0 and tick % 36 == 0:
            tg.send(f'Still waiting for payment... ({tick * 5 // 60}min elapsed)')
    tg.send('Payment status unclear - check portal manually.')
    return 'unclear'


# ──────────────────────────────────────────────
# COUNTDOWN TO 07:45 IST (5s REFRESH START)
# ──────────────────────────────────────────────
def countdown_to_waiting_room(cfg, tg):
    ptime = cfg.get('prep_time', '07:45:00')
    h, m, s = map(int, ptime.split(':'))
    now = now_ist()
    target = now.replace(hour=h, minute=m, second=s, microsecond=0)
    if target <= now:
        log('GO', f'Already past {ptime} IST — starting waiting-hall monitor immediately!')
        return
    diff = (target - now).total_seconds()
    log('WAIT', f'Parked on Tatkal page. 5s refresh starts at {ptime} IST ({diff/60:.1f} min)')
    tg.send(f'Parked on Tatkal page. Waiting-hall refresh starts at {ptime} IST ({diff/60:.1f} min).')
    while True:
        diff = (target - now_ist()).total_seconds()
        if diff <= 0:
            print()
            log('GO', f'{ptime} IST — Starting 5s refresh until waiting hall opens!')
            return
        hh, rem = divmod(int(diff), 3600); mm, ss = divmod(rem, 60)
        print(f'\r  [{hh:02d}h {mm:02d}m {ss:02d}s until {ptime} IST]', end='', flush=True)
        time.sleep(1)

def save_screenshot(driver, name='final'):
    ts = now_ist().strftime('%Y%m%d_%H%M%S')
    fp = SCRIPT_DIR / f'booking_{name}_{ts}.png'
    try:
        driver.save_screenshot(str(fp)); log('SCREENSHOT', fp.name); return fp
    except Exception: return None


# ──────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────
def run():
    cfg      = load_config()
    tg       = Telegram(cfg['tg_token'], cfg['tg_chat_id'])
    visitors = cfg['visitors']
    booking_date = cfg.get('booking_date') or \
        (now_ist() + timedelta(days=1)).strftime('%Y-%m-%d')

    log('START', '=== Mahakal Bhasma Aarti Cloud Bot v9 (Waiting Room + Queue) ===')
    log('DATE',  f'Booking date: {booking_date}')
    tg.send(
        f'Mahakal Bhasma Aarti Bot v9 started!\n'
        f'Booking date: {booking_date}\n'
        f'Visitors: {len(visitors)}\n'
        f'Waiting room: {cfg.get("waiting_room_time","07:50:00")} IST | '
        f'Queue opens: {cfg.get("booking_time","08:00:00")} IST'
    )

    log('BROWSER', 'Launching headless Chrome...')
    driver = create_driver()
    result = 'error'
    try:
        if not do_login(driver, cfg, tg):
            tg.send('Auto-login failed. Stopping.'); return
        log('NAV', f'Navigating to: {BHASMA_URL}')
        safe_get(driver, BHASMA_URL); time.sleep(2)
        countdown_to_waiting_room(cfg, tg)
        result = booking_loop(driver, cfg, visitors, tg)
        if result == 'gateway':
            result = handle_payment(driver, tg)
        elif result == 'success':
            log('FREE', 'Free pass confirmed! No payment needed.')
            tg.screenshot_and_send(driver,
                'FREE PASS CONFIRMED! JAI MAHAKAL! Your Bhasma Aarti slot is booked!')
        elif result == 'timeout':
            fp = save_screenshot(driver, 'timeout')
            if fp: tg.send_photo(fp, 'Booking timed out - screenshot attached')
        else:
            tg.send(f'Unexpected outcome: {result}')
        fp = save_screenshot(driver, 'final')
        if fp: tg.send_photo(fp, f'Final screenshot - result: {result}')
        for label in ['Receipt','Download','Print','Ticket','Confirmation']:
            if click_el(driver, [f'//a[contains(text(),"{label}")]',
                                   f'//button[contains(text(),"{label}")]'], timeout=2):
                log('RECEIPT', f'{label} triggered'); break
        log('DONE', 'JAI MAHAKAL!')
    except KeyboardInterrupt:
        log('STOP', 'Stopped by user'); tg.send('Bot manually stopped.')
    except Exception as e:
        log('CRASH', f'Error: {e}'); traceback.print_exc()
        try:
            fp = save_screenshot(driver, 'error')
            if fp: tg.send_photo(fp, f'Bot crashed!\n{str(e)[:300]}')
            else: tg.send(f'Bot crashed!\n{str(e)[:300]}')
        except Exception: pass
    finally:
        try: driver.quit()
        except Exception: pass

if __name__ == '__main__':
    run()
