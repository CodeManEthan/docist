"""``POST /billing/webhook``: Polar's signed subscription events.

A blueprint of its own so the CSRF check can exempt it the way it exempts the
api blueprint (utils/csrf.py): Polar authenticates with a signature, not a
cookie. The answer is fast and local: verify, dedupe on ``webhook-id``, apply
to the database, commit, 2xx. Nothing here calls Polar back.

  403  missing, wrong or stale signature (Polar retries; a real delivery
       re-signs with a fresh timestamp)
  400  signed but not JSON
  404  webhooks are not configured on this instance
  200  a replay of a ``webhook-id`` already processed
  202  accepted (applied, older than the stored state, or not relevant)
"""
import json

from flask import Blueprint, current_app, jsonify, request

from models import db
from utils import billing

bp = Blueprint('billing_webhook', __name__)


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

    if not billing.mark_processed(webhook_id, event.get('type')):
        db.session.rollback()
        return jsonify({'status': 'duplicate'}), 200
    outcome = billing.apply_event(event, fallback_time=timestamp)
    db.session.commit()
    return jsonify({'status': outcome}), 202
