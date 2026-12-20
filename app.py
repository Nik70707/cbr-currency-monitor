import os, sqlite3, io, csv, secrets, time, xml.etree.ElementTree as ET
from datetime import date, timedelta, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
import requests
from flask import Flask, request, redirect, url_for, render_template_string, flash, session, make_response, g
from jinja2 import DictLoader

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change-this-secret-before-deploy")
DB = os.getenv("DATABASE_PATH", "instance/currency.sqlite3")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
SCHEMA = """CREATE TABLE IF NOT EXISTS currencies(id INTEGER PRIMARY KEY,cbr_id TEXT UNIQUE NOT NULL,iso_code TEXT NOT NULL,name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rates(id INTEGER PRIMARY KEY,currency_id INTEGER NOT NULL REFERENCES currencies(id),rate_date TEXT NOT NULL,nominal INTEGER NOT NULL,value TEXT NOT NULL,per_unit TEXT NOT NULL,UNIQUE(currency_id,rate_date));
CREATE INDEX IF NOT EXISTS idx_rates ON rates(currency_id,rate_date);
CREATE TABLE IF NOT EXISTS loads(id INTEGER PRIMARY KEY,loaded_at TEXT NOT NULL,source TEXT NOT NULL,status TEXT NOT NULL,error_text TEXT,rate_date TEXT);"""
with sqlite3.connect(DB) as db:
    db.executescript(SCHEMA)

def getdb():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db

@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db: db.close()

def log_load(status, error=None, rate_date=None, source="Банк России"):
    getdb().execute("INSERT INTO loads(loaded_at,source,status,error_text,rate_date) VALUES(?,?,?,?,?)",
        (datetime.now(ZoneInfo("Europe/Moscow")).isoformat(timespec="seconds"), source, status, error, rate_date))
    getdb().commit()

def parse_decimal(value):
    try: return Decimal(value.replace(",", ".").strip())
    except (InvalidOperation, AttributeError): raise ValueError(f"Некорректное значение курса: {value!r}")

def fetch_xml(url, params):
    last = None
    for attempt in range(3):
        try:
            response = requests.get(url, params=params, timeout=10, headers={"User-Agent":"CurrencyMonitor/1.0"})
            response.raise_for_status()
            return response.content
        except requests.RequestException as exc:
            last = exc
            if attempt < 2: time.sleep(.25 * (attempt + 1))
    raise RuntimeError(f"Банк России недоступен: {last}")

def load_daily_xml():
    root = ET.fromstring(fetch_xml("https://www.cbr.ru/scripts/XML_daily.asp", {}))
    rate_date = date.fromisoformat("-".join(reversed(root.attrib["Date"].split(".")))).isoformat()
    result = []
    for item in root.findall("Valute"):
        nominal = int(item.findtext("Nominal", "1"))
        value = parse_decimal(item.findtext("Value", "0"))
        if nominal > 0 and value > 0:
            result.append((item.attrib["ID"], item.findtext("CharCode",""), item.findtext("Name",""),
                           nominal, value, value / Decimal(nominal)))
    return rate_date, result

def refresh_rates():
    db = getdb()
    try:
        rate_date, items = load_daily_xml()
        for cbr_id, iso, name, nominal, value, per_unit in items:
            db.execute("INSERT INTO currencies(cbr_id,iso_code,name) VALUES(?,?,?) ON CONFLICT(cbr_id) DO UPDATE SET iso_code=excluded.iso_code,name=excluded.name", (cbr_id,iso,name))
            currency_id = db.execute("SELECT id FROM currencies WHERE cbr_id=?", (cbr_id,)).fetchone()[0]
            db.execute("INSERT INTO rates(currency_id,rate_date,nominal,value,per_unit) VALUES(?,?,?,?,?) ON CONFLICT(currency_id,rate_date) DO UPDATE SET nominal=excluded.nominal,value=excluded.value,per_unit=excluded.per_unit",
                       (currency_id,rate_date,nominal,str(value),str(per_unit)))
        db.execute("INSERT INTO currencies(cbr_id,iso_code,name) VALUES('RUB','RUB','Российский рубль') ON CONFLICT(cbr_id) DO UPDATE SET name=excluded.name")
        rub_id = db.execute("SELECT id FROM currencies WHERE cbr_id='RUB'").fetchone()[0]
        db.execute("INSERT INTO rates(currency_id,rate_date,nominal,value,per_unit) VALUES(?,?,1,'1','1') ON CONFLICT(currency_id,rate_date) DO UPDATE SET per_unit='1',value='1',nominal=1", (rub_id,rate_date))
        db.commit()
        log_load("Успешно", rate_date=rate_date)
        return True, f"Загружено валют: {len(items)} + RUB. Дата курса: {rate_date}."
    except Exception as exc:
        db.rollback()
        log_load("Ошибка", str(exc))
        return False, f"Ошибка обновления; старый кэш сохранён: {exc}"

def get_history(currency_id, start, end):
    db = getdb()
    currency = db.execute("SELECT * FROM currencies WHERE id=?", (currency_id,)).fetchone()
    if not currency: raise ValueError("Валюта не найдена.")
    if end < start or (end-start).days > 89: raise ValueError("Период должен составлять не более 90 календарных дней.")
    cached = db.execute("SELECT COUNT(*) FROM rates WHERE currency_id=? AND rate_date BETWEEN ? AND ?", (currency_id,start.isoformat(),end.isoformat())).fetchone()[0]
    if currency["iso_code"] == "RUB":
        return db.execute("SELECT * FROM rates WHERE currency_id=? AND rate_date BETWEEN ? AND ? ORDER BY rate_date", (currency_id,start.isoformat(),end.isoformat())).fetchall()
    try:
        params = {"date_req1":start.strftime("%d/%m/%Y"),"date_req2":end.strftime("%d/%m/%Y"),"VAL_NM_RQ":currency["cbr_id"]}
        root = ET.fromstring(fetch_xml("https://www.cbr.ru/scripts/XML_dynamic.asp", params))
        for item in root.findall("Record"):
            d = date.fromisoformat("-".join(reversed(item.attrib["Date"].split(".")))).isoformat()
            nominal = int(item.findtext("Nominal","1")); value = parse_decimal(item.findtext("Value","0"))
            if nominal > 0 and value > 0:
                db.execute("INSERT INTO rates(currency_id,rate_date,nominal,value,per_unit) VALUES(?,?,?,?,?) ON CONFLICT(currency_id,rate_date) DO UPDATE SET nominal=excluded.nominal,value=excluded.value,per_unit=excluded.per_unit",
                           (currency_id,d,nominal,str(value),str(value/Decimal(nominal))))
        db.commit()
        log_load("История загружена", rate_date=end.isoformat())
    except Exception as exc:
        db.rollback()
        log_load("Ошибка истории; использован кэш" if cached else "Ошибка", str(exc))
        if not cached: raise
    return db.execute("SELECT * FROM rates WHERE currency_id=? AND rate_date BETWEEN ? AND ? ORDER BY rate_date", (currency_id,start.isoformat(),end.isoformat())).fetchall()

@app.before_request
def csrf_check():
    if request.method == "POST" and (not session.get("csrf") or request.form.get("csrf") != session["csrf"]):
        return "CSRF token invalid", 400

def csrf_token():
    if "csrf" not in session: session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]

BASE = """<!doctype html><html lang=ru><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Валютный монитор</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f4f7fb;color:#19283e;font:14px Arial,sans-serif}.wrap{max-width:1080px;margin:auto;padding:22px}header{background:#fff;border-bottom:1px solid #e5ebf3}.top{display:flex;justify-content:space-between;align-items:center}.brand{font-size:20px;font-weight:bold;color:#19283e;text-decoration:none}a{color:#2466ca;text-decoration:none}nav a{margin-left:20px;color:#52617a}h1{font-size:30px;margin:8px 0}h2{font-size:18px}.muted{color:#7d899d}.eyebrow{font-size:10px;letter-spacing:1.5px;color:#2466ca;font-weight:bold}.panel{background:#fff;border:1px solid #e5ebf3;border-radius:14px;padding:22px;margin:20px 0;box-shadow:0 4px 20px #1a365008}.hero{display:flex;justify-content:space-between;align-items:center;padding:30px 0}button{background:#2466ca;color:white;border:0;border-radius:8px;padding:12px 18px;font-weight:bold;cursor:pointer}input,select{border:1px solid #dce3ed;border-radius:8px;padding:11px;background:white;color:#19283e}label{display:flex;flex-direction:column;gap:7px;font-size:12px;font-weight:bold}table{width:100%;border-collapse:collapse;white-space:nowrap}th,td{text-align:left;padding:13px;border-bottom:1px solid #edf0f5}th{font-size:10px;color:#8290a4;text-transform:uppercase}.table{overflow:auto}.notice{padding:12px;border-radius:8px;margin:12px 0;background:#eaf5ee;color:#176b4b}.error{background:#fff0f0;color:#a33d45}.filters,.formrow{display:flex;gap:12px;align-items:end;flex-wrap:wrap}.metric,.result{display:inline-flex;flex-direction:column;gap:6px;padding:15px 20px;background:#f3f7ff;border-radius:10px;margin:14px 0}.metric strong,.result strong{font-size:26px;color:#2466ca}.chart{height:290px;margin:20px 0}.empty{text-align:center;padding:35px;color:#8290a4}@media(max-width:600px){.hero{align-items:flex-start;flex-direction:column;gap:10px}h1{font-size:24px}.panel{padding:15px}.top{gap:12px;flex-wrap:wrap}}
</style><script src=https://cdn.jsdelivr.net/npm/chart.js></script><header><div class='wrap top'><a class=brand href='/'>₽ Валютный монитор</a><nav><a href='/'>Валюты</a><a href='/converter'>Конвертер</a></nav></div></header><main class=wrap>{% for cat,msg in get_flashed_messages(with_categories=true) %}<div class='notice {{cat}}'>{{msg}}</div>{% endfor %}{% block body %}{% endblock %}</main></html>"""
app.jinja_loader = DictLoader({"base.html": BASE})

@app.get("/")
def index():
    db=getdb()
    currencies=db.execute("SELECT c.*,(SELECT MAX(rate_date) FROM rates r WHERE r.currency_id=c.id) rd,(SELECT per_unit FROM rates r WHERE r.currency_id=c.id ORDER BY rate_date DESC LIMIT 1) rate FROM currencies c ORDER BY iso_code").fetchall()
    loads=db.execute("SELECT * FROM loads ORDER BY id DESC LIMIT 8").fetchall()
    body="""{% extends 'base.html' %}{% block body %}<div class=hero><div><p class=eyebrow>ОФИЦИАЛЬНЫЕ ДАННЫЕ · ЦБ РФ</p><h1>Мониторинг валютных курсов</h1><p class=muted>Курсы валют к российскому рублю и динамика за период.</p></div><form method=post action=/refresh><input type=hidden name=csrf value='{{csrf}}'><button>↻ Загрузить курсы</button></form></div><section class=panel><h2>Справочник валют</h2>{% if currencies %}<div class=table><table><tr><th>Код</th><th>Валюта</th><th>Курс за единицу</th><th>Дата курса</th><th></th></tr>{% for c in currencies %}<tr><td><b>{{c.iso_code}}</b></td><td>{{c.name}}</td><td>{{'%.4f'|format(c.rate|float) if c.rate else '—'}} ₽</td><td>{{c.rd or '—'}}</td><td><a href='/history/{{c.id}}'>История →</a></td></tr>{% endfor %}</table></div>{% else %}<div class=empty>Данных пока нет. Нажмите «Загрузить курсы».</div>{% endif %}</section><section class=panel><h2>Состояние загрузок</h2>{% if loads %}<div class=table><table><tr><th>Время (Москва)</th><th>Источник</th><th>Статус</th><th>Дата курса</th><th>Ошибка</th></tr>{% for l in loads %}<tr><td>{{l.loaded_at}}</td><td>{{l.source}}</td><td>{{l.status}}</td><td>{{l.rate_date or '—'}}</td><td>{{l.error_text or '—'}}</td></tr>{% endfor %}</table></div>{% else %}<p class=muted>Операций пока не было.</p>{% endif %}</section>{% endblock %}"""
    return render_template_string(body, currencies=currencies, loads=loads, csrf=csrf_token())

@app.post("/refresh")
def refresh():
    ok,msg=refresh_rates(); flash(msg,"ok" if ok else "error"); return redirect("/")

@app.route("/history/<int:currency_id>",methods=["GET","POST"])
def history(currency_id):
    db=getdb(); currency=db.execute("SELECT * FROM currencies WHERE id=?",(currency_id,)).fetchone()
    if not currency:return "Валюта не найдена",404
    end=date.today(); start=end-timedelta(days=29); warning=None
    if request.method=="POST":
        try:start=date.fromisoformat(request.form["start"]);end=date.fromisoformat(request.form["end"])
        except (ValueError,KeyError):flash("Введите корректные даты.","error")
    rows=[]
    try:rows=get_history(currency_id,start,end)
    except Exception as exc:warning=str(exc)
    change=None
    if rows:
        first,last=Decimal(rows[0]["per_unit"]),Decimal(rows[-1]["per_unit"])
        if first:change=(last-first)/first*100
    labels=[r["rate_date"] for r in rows]; values=[float(Decimal(r["per_unit"])) for r in rows]
    body="""{% extends 'base.html' %}{% block body %}<p><a href='/'>← Все валюты</a></p><p class=eyebrow>ИСТОРИЯ КУРСА</p><h1>{{c.iso_code}} <span class=muted>{{c.name}}</span></h1><section class=panel><form method=post class=filters><input type=hidden name=csrf value='{{csrf}}'><label>С даты<input type=date name=start value='{{start}}' required></label><label>По дату<input type=date name=end value='{{end}}' required></label><button>Показать</button></form>{% if warning %}<div class='notice error'>{{warning}}. Сохранённые данные не удалены.</div>{% endif %}{% if change is not none %}<div class=metric>Изменение за период<strong>{{'%+.2f'|format(change)}}%</strong><small>{{rows[0].rate_date}} — {{rows[-1].rate_date}}</small></div>{% endif %}<div class=chart><canvas id=chart></canvas></div>{% if rows %}<p><a href='/export/{{c.id}}.csv?start={{start}}&end={{end}}'>↓ Экспорт CSV</a></p><div class=table><table><tr><th>Дата</th><th>Номинал</th><th>Значение, ₽</th><th>За 1 единицу, ₽</th></tr>{% for r in rows %}<tr><td>{{r.rate_date}}</td><td>{{r.nominal}}</td><td>{{r.value}}</td><td>{{'%.6f'|format(r.per_unit|float)}}</td></tr>{% endfor %}</table></div>{% else %}<div class=empty>За период данных нет.</div>{% endif %}</section><script>new Chart(document.getElementById('chart'),{type:'line',data:{labels:{{labels|tojson}},datasets:[{label:'Курс за единицу, ₽',data:{{values|tojson}},borderColor:'#2466ca',backgroundColor:'rgba(36,102,202,.1)',fill:true,tension:.2}]},options:{responsive:true,maintainAspectRatio:false}});</script>{% endblock %}"""
    return render_template_string(body,c=currency,rows=rows,start=start.isoformat(),end=end.isoformat(),change=change,labels=labels,values=values,csrf=csrf_token(),warning=warning)

@app.route("/converter",methods=["GET","POST"])
def converter():
    db=getdb(); currencies=db.execute("SELECT * FROM currencies ORDER BY iso_code").fetchall(); result=rate_date=None
    if request.method=="POST":
        try:
            amount=Decimal(request.form["amount"]); a=int(request.form["a"]); b=int(request.form["b"])
            if not amount.is_finite() or amount<=0:raise ValueError("Сумма должна быть положительной.")
            if a==b:
                result=amount; rate_date=db.execute("SELECT MAX(rate_date) FROM rates WHERE currency_id=?",(a,)).fetchone()[0]
            else:
                row=db.execute("SELECT x.rate_date,x.per_unit ax,y.per_unit by FROM rates x JOIN rates y ON x.rate_date=y.rate_date WHERE x.currency_id=? AND y.currency_id=? ORDER BY x.rate_date DESC LIMIT 1",(a,b)).fetchone()
                if not row:raise ValueError("Нет общей доступной даты курсов.")
                result=amount*Decimal(row["ax"])/Decimal(row["by"]);rate_date=row["rate_date"]
        except (ValueError,InvalidOperation,KeyError) as exc:flash(str(exc),"error")
    body="""{% extends 'base.html' %}{% block body %}<p class=eyebrow>РАСЧЁТ ЧЕРЕЗ РУБЛЬ</p><h1>Конвертер валют</h1><p class=muted>Кросс-курс на общую доступную дату официальных курсов.</p><section class=panel><form method=post class=formrow><input type=hidden name=csrf value='{{csrf}}'><label>Сумма<input name=amount type=number min=.01 step=.01 required placeholder=100></label><label>Из валюты<select name=a>{% for c in currencies %}<option value={{c.id}}>{{c.iso_code}} — {{c.name}}</option>{% endfor %}</select></label><label>В валюту<select name=b>{% for c in currencies %}<option value={{c.id}}>{{c.iso_code}} — {{c.name}}</option>{% endfor %}</select></label><button {% if not currencies %}disabled{% endif %}>Рассчитать</button></form>{% if result is not none %}<div class=result>Результат<strong>{{'%.2f'|format(result)}}</strong><small>Дата курсов: {{rate_date}}</small></div>{% endif %}</section>{% endblock %}"""
    return render_template_string(body,currencies=currencies,result=result,rate_date=rate_date,csrf=csrf_token())

@app.get("/export/<int:currency_id>.csv")
def export_csv(currency_id):
    db=getdb(); currency=db.execute("SELECT * FROM currencies WHERE id=?",(currency_id,)).fetchone()
    if not currency:return "Валюта не найдена",404
    query="SELECT * FROM rates WHERE currency_id=?"; args=[currency_id]
    if request.args.get("start"):query+=" AND rate_date>=?";args.append(request.args["start"])
    if request.args.get("end"):query+=" AND rate_date<=?";args.append(request.args["end"])
    rows=db.execute(query+" ORDER BY rate_date",args).fetchall()
    out=io.StringIO(); writer=csv.writer(out);writer.writerow(["date","iso_code","nominal","value_rub","rate_per_unit_rub"])
    for row in rows:writer.writerow([row["rate_date"],currency["iso_code"],row["nominal"],row["value"],row["per_unit"]])
    response=make_response("\ufeff"+out.getvalue());response.headers["Content-Type"]="text/csv; charset=utf-8";response.headers["Content-Disposition"]=f'attachment; filename={currency["iso_code"]}_history.csv';return response

if __name__ == "__main__":
    app.run(host="127.0.0.1",port=5000,debug=False)
