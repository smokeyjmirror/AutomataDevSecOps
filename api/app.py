import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from typing import Optional
from urllib.parse import urlsplit

import jwt
import psycopg2
import requests
from flask import Flask, jsonify, redirect, request, session
from flask_cors import CORS
from kafka import KafkaProducer
from psycopg2.extras import RealDictCursor

from coin_ledger import MINERS, hash_block
from inventory_assistant import answer_inventory_query
from oidc_auth import OIDCConfig

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY')
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', '').lower()
    in {'1', 'true', 'yes', 'on'},
    PERMANENT_SESSION_LIFETIME=timedelta(hours=1),
)
FRONTEND_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        'FRONTEND_ORIGINS', 'http://localhost:8000,http://localhost:8001'
    ).split(',')
    if origin.strip()
]
CORS(app, origins=FRONTEND_ORIGINS, supports_credentials=True)
OIDC = OIDCConfig.from_env()

DB_CONFIG = {
    'host': os.environ.get('PGHOST', 'localhost'),
    'dbname': os.environ.get('PGDATABASE', 'automata'),
    'user': os.environ.get('PGUSER', 'app_user'),
    'password': os.environ.get('PGPASSWORD'),
}
KAFKA_BOOTSTRAP_SERVERS = os.environ.get('KAFKA_BOOTSTRAP_SERVERS', 'localhost:9092')
COIN_INITIAL_BALANCE = Decimal('100.0000')
COIN_MAX_TRANSFER = Decimal('9999999999999999.9999')
GENESIS_TIMESTAMP = '2026-01-01T00:00:00+00:00'


def get_db_connection():
    return psycopg2.connect(**DB_CONFIG, cursor_factory=RealDictCursor)


def get_kafka_producer() -> Optional[KafkaProducer]:
    try:
        return KafkaProducer(
            bootstrap_servers=[KAFKA_BOOTSTRAP_SERVERS],
            value_serializer=lambda message: json.dumps(message).encode('utf-8'),
            api_version=(3, 7, 0),
        )
    except Exception:
        return None


def current_identity():
    identity = session.get('identity')
    return identity if isinstance(identity, dict) else None


def require_roles(*allowed_roles):
    def decorator(handler):
        @wraps(handler)
        def wrapped(*args, **kwargs):
            identity = current_identity()
            if identity is None:
                return jsonify({'error': 'Authentication required'}), 401
            if not set(identity.get('roles', [])).intersection(allowed_roles):
                return jsonify({'error': 'Insufficient permissions'}), 403
            return handler(*args, **kwargs)

        return wrapped

    return decorator


def configured_oidc_metadata():
    if not app.secret_key:
        raise RuntimeError('FLASK_SECRET_KEY must be configured for OIDC sessions')
    return OIDC.load_metadata()


def allowed_return_origin(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme not in {'http', 'https'}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in {'', '/'}
        or parsed.query
        or parsed.fragment
    ):
        return None
    origin = f'{parsed.scheme}://{parsed.netloc}'
    return origin if origin in FRONTEND_ORIGINS else None


def get_active_client_for_identity(identity):
    email = identity.get('email')
    if not isinstance(email, str):
        return None
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, company_name, contact_email
                FROM clients
                WHERE LOWER(contact_email) = %s AND account_status = 'active';
                """,
                (email,),
            )
            return cur.fetchone()


def initialize_database():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(100) NOT NULL UNIQUE,
                    kind VARCHAR(50) NOT NULL,
                    capability TEXT NOT NULL,
                    rate_per_hour NUMERIC(10,2) NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'available'
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS clients (
                    id SERIAL PRIMARY KEY,
                    company_name VARCHAR(150) NOT NULL,
                    contact_email VARCHAR(150) NOT NULL UNIQUE,
                    account_status VARCHAR(20) NOT NULL DEFAULT 'active'
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id SERIAL PRIMARY KEY,
                    client_id INTEGER REFERENCES clients(id),
                    agent_id INTEGER REFERENCES agents(id),
                    task TEXT NOT NULL,
                    duration_hours INTEGER NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'queued',
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    completed_at TIMESTAMP
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS inventory_items (
                    id SERIAL PRIMARY KEY,
                    sku VARCHAR(50) NOT NULL UNIQUE,
                    name VARCHAR(150) NOT NULL UNIQUE,
                    quantity INTEGER NOT NULL CHECK (quantity >= 0),
                    reorder_point INTEGER NOT NULL CHECK (reorder_point >= 0),
                    target_stock INTEGER NOT NULL CHECK (target_stock >= reorder_point)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS coin_wallets (
                    client_id INTEGER PRIMARY KEY REFERENCES clients(id),
                    balance NUMERIC(20, 4) NOT NULL DEFAULT 0 CHECK (balance >= 0),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS coin_blocks (
                    height BIGINT PRIMARY KEY CHECK (height >= 0),
                    previous_hash CHAR(64) NOT NULL,
                    block_hash CHAR(64) NOT NULL UNIQUE,
                    miner_id SMALLINT NOT NULL,
                    transactions JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS coin_transfers (
                    id BIGSERIAL PRIMARY KEY,
                    block_height BIGINT REFERENCES coin_blocks(height),
                    sender_client_id INTEGER NOT NULL REFERENCES clients(id),
                    recipient_client_id INTEGER NOT NULL REFERENCES clients(id),
                    amount NUMERIC(20, 4) NOT NULL CHECK (amount > 0),
                    created_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            cur.execute(
                """
                INSERT INTO agents (name, kind, capability, rate_per_hour, status)
                VALUES
                    ('Atlas', 'Research Agent', 'Threat intelligence and reconnaissance', 85.00, 'available'),
                    ('Mira', 'Ops Agent', 'Infrastructure hardening and deployment support', 95.00, 'available'),
                    ('Nova', 'Content Agent', 'Policy summaries and internal documentation', 60.00, 'available')
                ON CONFLICT (name) DO NOTHING;
                """
            )
            cur.execute(
                """
                INSERT INTO clients (company_name, contact_email, account_status)
                VALUES
                    ('Apex Labs', 'ops@apexlabs.example', 'active'),
                    ('Northstar Secure', 'security@northstar.example', 'active'),
                    ('Blue Harbor', 'dm@blueharbor.example', 'active')
                ON CONFLICT (contact_email) DO NOTHING;
                """
            )
            cur.execute(
                """
                INSERT INTO inventory_items (sku, name, quantity, reorder_point, target_stock)
                VALUES
                    ('FLT-100', 'Nebula Filter', 4, 5, 20),
                    ('CRY-210', 'Cryo Cell', 18, 6, 24),
                    ('SEAL-305', 'Docking Seal', 7, 10, 30),
                    ('CAB-440', 'Quantum Cable', 42, 12, 48),
                    ('SEN-520', 'Cargo Sensor', 0, 4, 16)
                ON CONFLICT (sku) DO NOTHING;
                """
            )
            cur.execute(
                """
                INSERT INTO coin_wallets (client_id, balance)
                SELECT id,
                       CASE WHEN NOT EXISTS (SELECT 1 FROM coin_blocks)
                            THEN %s ELSE 0 END
                FROM clients
                ON CONFLICT (client_id) DO NOTHING;
                """,
                (COIN_INITIAL_BALANCE,),
            )
            cur.execute('SELECT height FROM coin_blocks ORDER BY height LIMIT 1;')
            if cur.fetchone() is None:
                cur.execute(
                    'SELECT client_id, balance FROM coin_wallets ORDER BY client_id;'
                )
                initial_credits = [
                    {
                        'type': 'demo_credit',
                        'recipient_client_id': row['client_id'],
                        'amount': str(row['balance']),
                    }
                    for row in cur.fetchall()
                ]
                genesis = {
                    'height': 0,
                    'previous_hash': '0' * 64,
                    'miner_id': 0,
                    'transactions': initial_credits,
                    'created_at': GENESIS_TIMESTAMP,
                }
                cur.execute(
                    """
                    INSERT INTO coin_blocks
                        (height, previous_hash, block_hash, miner_id, transactions, created_at)
                    VALUES (0, %s, %s, 0, %s::jsonb, %s);
                    """,
                    (
                        genesis['previous_hash'],
                        hash_block(genesis),
                        json.dumps(initial_credits, sort_keys=True),
                        GENESIS_TIMESTAMP,
                    ),
                )
            conn.commit()


@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'healthy', 'service': 'automata-api'}), 200


@app.route('/auth/login', methods=['GET'])
def login():
    return_origin = allowed_return_origin(request.args.get('return_to'))
    if return_origin is None:
        return jsonify({'error': 'return_to must be an allowed frontend origin'}), 400

    try:
        metadata = configured_oidc_metadata()
        authorization_url, login_state = OIDC.authorization_url(
            metadata, OIDC.redirect_uri
        )
    except (requests.RequestException, RuntimeError, ValueError):
        app.logger.exception('Unable to start OIDC authorization')
        return jsonify({'error': 'OIDC provider is unavailable or misconfigured'}), 503

    session.clear()
    session['oidc_login'] = login_state
    session['return_to'] = return_origin
    return redirect(authorization_url)


@app.route('/auth/callback', methods=['GET'])
def oidc_callback():
    if request.args.get('error'):
        session.clear()
        return jsonify({'error': 'OIDC sign-in was not completed'}), 401

    login_state = session.get('oidc_login')
    state = request.args.get('state')
    code = request.args.get('code')
    expected_state = login_state.get('state') if isinstance(login_state, dict) else None
    if (
        not isinstance(login_state, dict)
        or not isinstance(state, str)
        or not isinstance(expected_state, str)
        or not secrets.compare_digest(state, expected_state)
        or not isinstance(code, str)
        or not code
        or not isinstance(login_state.get('nonce'), str)
        or not isinstance(login_state.get('code_verifier'), str)
    ):
        session.clear()
        return jsonify({'error': 'OIDC state or authorization code is invalid'}), 400

    return_origin = allowed_return_origin(session.get('return_to'))
    if return_origin is None:
        session.clear()
        return jsonify({'error': 'OIDC return destination is invalid'}), 400

    try:
        metadata = configured_oidc_metadata()
        token_response = OIDC.exchange_code(
            metadata, code, login_state['code_verifier']
        )
        claims = OIDC.validate_id_token(
            metadata, token_response['id_token'], login_state['nonce']
        )
    except (requests.RequestException, RuntimeError, ValueError, jwt.PyJWTError):
        app.logger.exception('OIDC authorization callback failed')
        session.clear()
        return jsonify({'error': 'OIDC sign-in could not be validated'}), 401

    subject = claims.get('sub')
    roles = OIDC.roles_from_claims(claims)
    if not isinstance(subject, str) or not subject:
        session.clear()
        return jsonify({'error': 'OIDC identity is missing a subject'}), 401
    if not set(roles).intersection({OIDC.customer_role, OIDC.staff_role}):
        session.clear()
        return jsonify({'error': 'OIDC identity has no application role'}), 403

    session.clear()
    session.permanent = True
    session['identity'] = {
        'sub': subject,
        'email': OIDC.email_from_claims(claims),
        'roles': roles,
    }
    return redirect(return_origin)


@app.route('/auth/me', methods=['GET'])
def get_authenticated_identity():
    identity = current_identity()
    if identity is None:
        return jsonify({'error': 'Authentication required'}), 401
    return jsonify(identity), 200


@app.route('/auth/logout', methods=['POST'])
def logout():
    return_origin = allowed_return_origin(request.args.get('return_to'))
    if return_origin is None:
        return jsonify({'error': 'return_to must be an allowed frontend origin'}), 400

    session.clear()
    try:
        metadata = OIDC.load_metadata()
        redirect_url = OIDC.logout_url(metadata, return_origin)
    except (requests.RequestException, RuntimeError, ValueError):
        app.logger.exception('OIDC provider logout is unavailable')
        redirect_url = None
    return jsonify({'redirect_url': redirect_url or return_origin}), 200


@app.route('/agents', methods=['GET'])
def get_agents():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM agents ORDER BY id;')
            return jsonify(cur.fetchall()), 200


@app.route('/clients', methods=['GET'])
@require_roles(OIDC.staff_role)
def get_clients():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM clients ORDER BY id;')
            return jsonify(cur.fetchall()), 200


@app.route('/jobs', methods=['GET'])
@require_roles(OIDC.customer_role, OIDC.staff_role)
def get_jobs():
    identity = current_identity()
    client = None
    if OIDC.staff_role not in identity.get('roles', []):
        client = get_active_client_for_identity(identity)
        if client is None:
            return jsonify({'error': 'No active client account matches this identity'}), 403

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            query = """
                SELECT j.*, a.name AS agent_name, c.company_name AS client_name
                FROM jobs j
                LEFT JOIN agents a ON a.id = j.agent_id
                LEFT JOIN clients c ON c.id = j.client_id
            """
            if client is not None:
                cur.execute(
                    query + ' WHERE j.client_id = %s ORDER BY j.created_at DESC;',
                    (client['id'],),
                )
            else:
                cur.execute(query + ' ORDER BY j.created_at DESC;')
            return jsonify(cur.fetchall()), 200


@app.route('/inventory', methods=['GET'])
def get_inventory():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM inventory_items ORDER BY name;')
            return jsonify(cur.fetchall()), 200


@app.route('/coin', methods=['GET'])
@require_roles(OIDC.customer_role)
def get_coin_dashboard():
    client = get_active_client_for_identity(current_identity())
    if client is None:
        return jsonify({'error': 'No active client account matches this identity'}), 403

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO coin_wallets (client_id, balance)
                VALUES (%s, 0)
                ON CONFLICT (client_id) DO NOTHING;
                """,
                (client['id'],),
            )
            cur.execute(
                'SELECT balance FROM coin_wallets WHERE client_id = %s;',
                (client['id'],),
            )
            wallet = cur.fetchone()
            cur.execute(
                """
                SELECT height, previous_hash, block_hash, miner_id, created_at
                FROM coin_blocks
                ORDER BY height DESC
                LIMIT 20;
                """
            )
            blocks = cur.fetchall()
            cur.execute(
                """
                SELECT t.id, t.block_height, t.amount, t.created_at,
                       CASE WHEN t.sender_client_id = %s THEN 'sent' ELSE 'received' END AS direction,
                       c.company_name AS counterparty
                FROM coin_transfers t
                JOIN clients c
                  ON c.id = CASE WHEN t.sender_client_id = %s
                                 THEN t.recipient_client_id ELSE t.sender_client_id END
                WHERE t.sender_client_id = %s OR t.recipient_client_id = %s
                ORDER BY t.id DESC
                LIMIT 20;
                """,
                (client['id'], client['id'], client['id'], client['id']),
            )
            transfers = cur.fetchall()

    return jsonify({
        'name': 'Orivane',
        'symbol': 'ORI-SIM',
        'simulation': True,
        'balance': str(wallet['balance']),
        'miners': MINERS,
        'blocks': blocks,
        'transfers': transfers,
    }), 200


@app.route('/coin/transfers', methods=['POST'])
@require_roles(OIDC.customer_role)
def create_coin_transfer():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'A JSON object is required'}), 400

    recipient_email = payload.get('recipient_email')
    if not isinstance(recipient_email, str) or not recipient_email.strip():
        return jsonify({'error': 'recipient_email must be a non-empty email address'}), 400

    amount_value = payload.get('amount')
    if isinstance(amount_value, bool) or not isinstance(amount_value, (str, int, float)):
        return jsonify({'error': 'amount must be a positive number with up to 4 decimal places'}), 400
    try:
        amount = Decimal(str(amount_value))
        if (
            not amount.is_finite()
            or amount <= 0
            or amount > COIN_MAX_TRANSFER
            or amount != amount.quantize(Decimal('0.0001'))
        ):
            raise InvalidOperation
    except InvalidOperation:
        return jsonify({'error': 'amount must be a positive number with up to 4 decimal places'}), 400

    sender = get_active_client_for_identity(current_identity())
    if sender is None:
        return jsonify({'error': 'No active client account matches this identity'}), 403

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id
                FROM clients
                WHERE LOWER(contact_email) = %s AND account_status = 'active';
                """,
                (recipient_email.strip().lower(),),
            )
            recipient = cur.fetchone()
            if recipient is None or recipient['id'] == sender['id']:
                return jsonify({'error': 'Recipient must be a different active customer account'}), 400

            for client_id in sorted((sender['id'], recipient['id'])):
                cur.execute(
                    """
                    INSERT INTO coin_wallets (client_id, balance)
                    VALUES (%s, 0)
                    ON CONFLICT (client_id) DO NOTHING;
                    """,
                    (client_id,),
                )
            cur.execute(
                """
                SELECT client_id, balance
                FROM coin_wallets
                WHERE client_id IN (%s, %s)
                ORDER BY client_id
                FOR UPDATE;
                """,
                (sender['id'], recipient['id']),
            )
            wallets = {row['client_id']: row for row in cur.fetchall()}
            if amount > wallets[sender['id']]['balance']:
                return jsonify({'error': 'Insufficient Orivane demo credits'}), 400

            cur.execute(
                'SELECT height, block_hash FROM coin_blocks ORDER BY height DESC LIMIT 1 FOR UPDATE;'
            )
            previous_block = cur.fetchone()
            if previous_block is None:
                raise RuntimeError('The Orivane demo ledger has no genesis block')

            height = previous_block['height'] + 1
            miner_id = ((height - 1) % len(MINERS)) + 1
            created_at = datetime.now(timezone.utc).isoformat()
            cur.execute(
                """
                INSERT INTO coin_transfers
                    (sender_client_id, recipient_client_id, amount, created_at)
                VALUES (%s, %s, %s, %s)
                RETURNING id;
                """,
                (sender['id'], recipient['id'], amount, created_at),
            )
            transfer_id = cur.fetchone()['id']
            transaction = {
                'id': transfer_id,
                'sender_client_id': sender['id'],
                'recipient_client_id': recipient['id'],
                'amount': format(amount, '.4f'),
                'created_at': created_at,
            }
            block = {
                'height': height,
                'previous_hash': previous_block['block_hash'].strip(),
                'miner_id': miner_id,
                'transactions': [transaction],
                'created_at': created_at,
            }
            block_hash = hash_block(block)
            cur.execute(
                """
                INSERT INTO coin_blocks
                    (height, previous_hash, block_hash, miner_id, transactions, created_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s);
                """,
                (
                    height,
                    block['previous_hash'],
                    block_hash,
                    miner_id,
                    json.dumps(block['transactions'], sort_keys=True),
                    created_at,
                ),
            )
            cur.execute(
                'UPDATE coin_transfers SET block_height = %s WHERE id = %s;',
                (height, transfer_id),
            )
            cur.execute(
                'UPDATE coin_wallets SET balance = balance - %s WHERE client_id = %s;',
                (amount, sender['id']),
            )
            cur.execute(
                'UPDATE coin_wallets SET balance = balance + %s WHERE client_id = %s;',
                (amount, recipient['id']),
            )
            conn.commit()

    return jsonify({
        'id': transfer_id,
        'block_height': height,
        'block_hash': block_hash,
        'miner': MINERS[miner_id - 1]['name'],
        'amount': format(amount, '.4f'),
    }), 201


@app.route('/assistant/chat', methods=['POST'])
def chat_with_inventory_assistant():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'A JSON object with a query is required'}), 400

    query = payload.get('query')
    if not isinstance(query, str) or not query.strip():
        return jsonify({'error': 'query must be a non-empty string'}), 400
    if len(query) > 500:
        return jsonify({'error': 'query must be 500 characters or fewer'}), 400

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM inventory_items ORDER BY name;')
            inventory = cur.fetchall()

    return jsonify(answer_inventory_query(query.strip(), inventory)), 200


@app.route('/jobs', methods=['POST'])
@require_roles(OIDC.customer_role)
def create_job():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'A JSON object is required'}), 400
    identity = current_identity()
    client = get_active_client_for_identity(identity)
    if client is None:
        return jsonify({'error': 'No active client account matches this identity'}), 403
    agent_id = payload.get('agent_id')
    task = payload.get('task')
    duration_hours = payload.get('duration_hours', 1)

    if not agent_id or not isinstance(task, str) or not task.strip():
        return jsonify({'error': 'agent_id and a non-empty task are required'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO jobs (client_id, agent_id, task, duration_hours, status, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, 'queued', NOW(), NOW())
                    RETURNING *;
                    """,
                    (client['id'], agent_id, task.strip(), duration_hours),
                )
                job = cur.fetchone()
                conn.commit()

        producer = get_kafka_producer()
        if producer is not None:
            producer.send('automata.jobs', {'job_id': job['id'], 'status': 'queued'})
            producer.flush()

        return jsonify(job), 201
    except Exception as exc:  # pragma: no cover - debug surface for local dev
        return jsonify({'error': str(exc)}), 500


@app.route('/seed', methods=['POST'])
@require_roles(OIDC.staff_role)
def seed_demo_data():
    initialize_database()
    return jsonify({'status': 'seeded'}), 200


if __name__ == '__main__':
    initialize_database()
    debug = os.environ.get('FLASK_DEBUG', '').strip().lower() in {'1', 'true', 'yes', 'on'}
    app.run(host='0.0.0.0', port=5000, debug=debug)
