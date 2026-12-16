"""
review.py — The page behind the "Approve, edit or skip" link in Slack.

Slack buttons need n8n on HTTPS; the bot itself already is, so each job gets a private
link here instead. The link carries a signature made with BOT_API_SECRET, so it can't be
guessed. Opening it never sends anything (Slack and browsers may preload links): only the
Approve button does.
"""

import hmac
import json
import re

from flask import Blueprint, abort, make_response, render_template_string, request

import config
import cover_letter
import db
import events
import pipeline

review = Blueprint("review", __name__, url_prefix="/review")

EDITABLE = ("pending", "failed")


def _page(app: dict | None, message: str = "", ok: bool = True, code: int = 200):
    job = json.loads(app["job_json"] or "{}") if app else {}
    # The open questions are listed separately on the page, and kept up to date there.
    warning = ((app or {}).get("error") or "").split(cover_letter.NEEDS_NOTE)[0].strip()
    resp = make_response(render_template_string(
        _TEMPLATE, app=app, warning=warning, job=job, message=message, ok=ok,
        editable=bool(app) and app["status"] in EDITABLE,
        budget=events._budget(job), answers=db.answers_of(app) if app else [],
        missing=pipeline.missing_input(app) if app else [],
        max_letter=pipeline.MAX_LETTER), code)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


def _save(app: dict) -> str | None:
    """Store the edited letter, answers and (from the portal) bid and boost. Returns an error message or None."""
    letter = request.form.get("letter", "").replace("\r\n", "\n").strip()
    if not letter:
        return "The letter is empty."
    if len(letter) > pipeline.MAX_LETTER:
        return f"The letter is {len(letter)} characters; Upwork allows {pipeline.MAX_LETTER}."
    bid = app["bid"]
    if "bid" in request.form:
        try:
            bid = round(float(request.form["bid"].replace(",", "").replace("$", "")), 2)
        except ValueError:
            return "The bid isn't a number."
        if not 3 <= bid <= 100000:
            return "The bid must be between $3 and $100,000."
    boost = app.get("boost")
    if "boost" in request.form:
        text = request.form["boost"].strip() or "0"
        if not re.fullmatch(r"\d{1,6}", text):
            return "The boost must be a whole number of Connects."
        boost = int(text) or None
        most = int(config.load_filters()["apply"].get("max_boost", 150))
        balance = (db.get_setting("connects") or {}).get("balance")
        if boost and boost > most:
            return f"A boost of {boost} is over your limit of {most} Connects. You can change the limit under Rules."
        if boost and balance is not None and boost >= balance:
            return f"You have {balance} Connects, which isn't enough to boost with {boost}."
    answers = db.answers_of(app)
    for i, item in enumerate(answers):
        item["answer"] = request.form.get(f"answer_{i}", item["answer"]).replace("\r\n", "\n").strip()
    db.update_application(app["job_id"], letter=letter, bid=bid, boost=boost, answers=json.dumps(answers))
    return None


@review.route("/<job_id>/<token>", methods=["GET", "POST"])
def review_job(job_id, token):
    if not config.BOT_API_SECRET or not hmac.compare_digest(token.encode(), events.review_token(job_id).encode()):
        abort(404)
    app = db.get_application(job_id)
    if not app:
        return _page(None, code=404)
    if request.method == "GET":
        return _page(app)

    if app["status"] not in EDITABLE:
        return _page(app, f"Nothing changed: this job is already {app['status']}.", ok=False)
    filters = config.load_filters()
    action = request.form.get("action")
    if action == "skip":
        result = pipeline.skip_application(job_id, filters, notify=False)
    elif action in ("save", "apply"):
        error = _save(app)
        if error:
            return _page(app, error, ok=False)
        if action == "save":
            result = {"ok": True, "message": "Saved. Nothing has been sent yet."}
        else:
            db.update_application(job_id, mode="approval")   # Slack then says "you approved"
            result = pipeline.apply_application(job_id, filters)
    else:
        abort(400)
    return _page(db.get_application(job_id), result["message"], ok=result["ok"])


_TEMPLATE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Review proposal</title>
<style>
body{font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#f5f7fa;color:#1a1a2e;margin:0;padding:1rem}
main{max-width:720px;margin:0 auto;background:#fff;border-radius:10px;padding:1.25rem;box-shadow:0 1px 4px rgba(0,0,0,.08)}
h1{font-size:1.25rem;margin:0 0 .25rem}.meta{color:#555;margin:0 0 1rem}
label{display:block;font-weight:600;margin:1.1rem 0 .3rem}
textarea{width:100%;box-sizing:border-box;font:inherit;padding:.7rem;border:1px solid #bbb;border-radius:7px}
.note{padding:.7rem 1rem;border-radius:7px;margin:0 0 1rem}.ok{background:#e8f5e9;color:#1b5e20}.err{background:#ffebee;color:#b71c1c}
.warn{background:#fff8e1;color:#6b4a00}.hint{color:#555;font-size:.9rem}.desc{white-space:pre-wrap;overflow-wrap:anywhere}
.row{display:flex;gap:.6rem;flex-wrap:wrap;margin-top:1.2rem}
button{font:inherit;font-weight:600;min-height:44px;padding:.5rem 1.1rem;border-radius:7px;border:1px solid #bbb;background:#fff;cursor:pointer}
button.go{background:#108a00;border-color:#108a00;color:#fff}a{color:#0b6e00}summary{cursor:pointer;margin-top:1rem;font-weight:600}
</style></head><body><main>
{% if not app %}<h1>This job isn't stored any more</h1>
<p>The bot was probably restarted, which clears its list. If the job is still open, it will send you a new Slack message with a fresh link.</p>
{% else %}
<h1>{{ app.title }}</h1>
<p class="meta">{{ budget }} &middot; our bid ${{ "{:,.0f}".format(app.bid or 0) }} &middot; status: {{ app.status }}
{% if job.job_url %}&middot; <a href="{{ job.job_url }}" target="_blank" rel="noopener noreferrer">Open on Upwork</a>{% endif %}</p>
{% if message %}<p class="note {{ 'ok' if ok else 'err' }}" role="status">{{ message }}</p>{% endif %}
{% if warning and editable and warning != message %}<p class="note warn">{{ warning }}</p>{% endif %}
{% if editable %}
{% if missing %}<div class="note warn">Needs your answer before it can be sent:<ul>{% for m in missing %}<li>{{ m }}</li>{% endfor %}</ul></div>{% endif %}
<form method="post">
<label for="letter">Cover letter</label>
<textarea id="letter" name="letter" rows="15" maxlength="{{ max_letter }}">{{ app.letter }}</textarea>
<div class="hint"><span id="count">{{ app.letter|length }}</span> characters</div>
{% for a in answers %}<label for="a{{ loop.index0 }}">{{ a.question }}</label>
{% if a.needs %}<div class="hint">What's missing: {{ a.needs }}</div>{% endif %}
<textarea id="a{{ loop.index0 }}" name="answer_{{ loop.index0 }}" rows="5">{{ a.answer }}</textarea>{% endfor %}
<div class="row"><button class="go" name="action" value="apply">Approve and send</button>
<button name="action" value="save">Save only</button><button name="action" value="skip">Skip this job</button></div>
<p class="hint">Approve sends the proposal to the client and spends Connects.{% if app.boost %} That includes the boost of {{ app.boost }} Connects you set in the portal.{% endif %}</p>
</form>
<script>const t=document.getElementById('letter'),c=document.getElementById('count');t.addEventListener('input',()=>{c.textContent=t.value.length});</script>
{% else %}<label>Cover letter</label><div class="desc">{{ app.letter }}</div>
{% for a in answers %}<label>{{ a.question }}</label><div class="desc">{{ a.answer }}</div>{% endfor %}{% endif %}
<details><summary>Job description</summary><p class="desc">{{ job.description }}</p></details>
{% endif %}</main></body></html>"""
