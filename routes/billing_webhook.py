"""``POST /billing/webhook``: Polar's signed subscription events.

A blueprint of its own, so the CSRF check can exempt this one endpoint by
name (utils/csrf.py): Polar authenticates with a signature, not a cookie.
The answer is quick: verify, handle the event under the user's row lock,
record the ``webhook-id`` in the same transaction, commit, 2xx. The only call
back to Polar is a revoke of a still-charging subscription that names no live
account (utils/billing.py), and its failure is never answered with an error:
Polar turns an endpoint off after 10 failed deliveries in a row, which would
stop every billing event. The revoke is retried hourly instead.

  404  webhooks are not configured on this instance (no secret)
  403  missing, wrong or stale signature (Polar retries; a real delivery
       re-signs with a fresh timestamp)
  400  signed but not a JSON object
  200  ``duplicate``: this ``webhook-id`` was handled already, or a
       delivery of it racing this one finished first
  202  ``applied``, ``stale`` (older than the stored state) or ``ignored``
       (not a subscription event, another product's subscription, no live
       account, or a late event about an older subscription)
"""
import json

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy.exc import IntegrityError

from models import db
from utils import billing

bp = Blueprint('billing_webhook', __name__)


def _duplicate():
    return jsonify({'status': 'duplicate'}), 200


@bp.route('/billing/webhook', methods=['POST'])
def webhook():
    secret = billing.webhook_secret()
    if not secret:
        return jsonify({'error': 'Not found.'}), 404
    body = request.get_data(cache=True)
    try:
        webhook_id, timestamp = billing.verify_signature(body, request.headers, secret)
    except billing.SignatureError as exc:
        current_app.logger.warning('Polar webhook refused: %s', exc)
        return jsonify({'error': 'Invalid signature.'}), 403
    try:
        event = json.loads(body)
    except ValueError:
        return jsonify({'error': 'Invalid JSON.'}), 400
    if not isinstance(event, dict):
        return jsonify({'error': 'Invalid JSON.'}), 400

    # Two tries: a unique-key clash at commit is either a delivery of the
    # same webhook-id that finished first (a duplicate), or another event
    # that stored the same pending revoke first, in which case the second
    # try finds its row and updates it.
    for attempt in (1, 2):
        try:
            outcome = billing.handle_event(event, webhook_id, fallback_time=timestamp)
            if outcome == 'duplicate':
                db.session.rollback()
                return _duplicate()
            db.session.commit()
            return jsonify({'status': outcome}), 202
        except IntegrityError:
            db.session.rollback()
            if billing.is_processed(webhook_id):
                return _duplicate()
            if attempt == 2:
                raise
