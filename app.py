# -*- coding: utf-8 -*-
"""
TurboVenda — SaaS CRM multi-tenant
Prospecção IA + CRM + Email + WhatsApp + Agendamento
"""

import datetime as _dt
import hashlib
import hmac as _hmac
import json
import math
import os
import random
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import quote as _urlquote, urlparse as _urlparse
import bcrypt
from cryptography.fernet import Fernet, InvalidToken
import psycopg2
import psycopg2.extras
import psycopg2.pool
from psycopg2 import sql as psql
from functools import lru_cache, wraps
import logging
from flask import (Flask, abort, g, jsonify, make_response, redirect,
                   render_template, request, send_file, session, url_for)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
try:
    import sentry_sdk
    _sentry_dsn = os.environ.get('SENTRY_DSN', '')
    if _sentry_dsn:
        sentry_sdk.init(dsn=_sentry_dsn, traces_sample_rate=0.1,
                        profiles_sample_rate=0.1)
except ImportError:
    pass

from validacao_contato import email_valido, limpar_contatos
import emails_funil
import oferta as _oferta
import contas as _contas
import primeira_busca as _primeira_busca
import assinatura_cartao as _cartao
from pseo_data import (CNAE_B2B, CNAE_POR_CODIGO, CNAE_POR_SLUG,
                       PORTE_LABELS, UF_NOMES, cnae_formatado, do_uf,
                       no_uf, nome_municipio, slugify)
# Caminhos por cliente (sessão, QR e status do WhatsApp; sessão do LinkedIn)
from robo_pili import regras as _regras

app = Flask(__name__)
logging.basicConfig(
    level=logging.INFO,
    format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
    datefmt='%Y-%m-%dT%H:%M:%S')
logger = logging.getLogger(__name__)


class _SemDadoPessoal(logging.Filter):
    """LGPD nos logs (QA-LGPD-001): mascara e-mail, CPF e segredos em qualquer
    linha (ex.: 'Unipile OK -> fulano@empresa.com' vira 'f***@empresa.com')."""
    _EMAIL = re.compile(r'\b([A-Za-z0-9])[A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)')
    _CPF = re.compile(r'(?<![\d./-])\d{3}\.\d{3}\.\d{3}-\d{2}(?![\d./-])')
    _SEGREDO = re.compile(r'(?i)\b(bearer\s+|token[=:]\s*|apikey=|api_key=|senha[=:]\s*|password[=:]\s*)[^\s&"\',]+')

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        novo = self._SEGREDO.sub(r'\1***', self._CPF.sub('***.***.***-**', self._EMAIL.sub(r'\1***@\2', msg)))
        if novo != msg:
            record.msg, record.args = novo, ()
        return True


for _h in logging.getLogger().handlers:
    _h.addFilter(_SemDadoPessoal())

_secret = os.environ.get('SECRET_KEY', '')
if not _secret or _secret == 'mv-saas-2025-change-in-prod':
    if os.environ.get('RAILWAY_ENVIRONMENT') or os.environ.get('RENDER') or os.environ.get('FLY_APP_NAME'):
        logger.critical('SECRET_KEY nao definido em producao — defina a variavel de ambiente')
        sys.exit(1)
    _secret = secrets.token_hex(32)
    logger.warning('SECRET_KEY não definido — gerado temporário')
app.secret_key = _secret

_is_production = bool(os.environ.get('RAILWAY_ENVIRONMENT') or os.environ.get('RENDER') or os.environ.get('FLY_APP_NAME'))
app.config['TEMPLATES_AUTO_RELOAD'] = not _is_production
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 300 if _is_production else 0
app.config['PREFERRED_URL_SCHEME'] = 'https'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SECURE'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = _dt.timedelta(hours=8)

from werkzeug.middleware.proxy_fix import ProxyFix
# Visitante → proxy do Railway → nginx → gunicorn. O nginx acrescenta ao
# X-Forwarded-For o IP do proxy do Railway, então o do visitante é o penúltimo.
# Com x_for=1 o app tomava o proxy pelo cliente: todos os visitantes dividiam o
# mesmo limite (200/min, e 5 cadastros/min) e quem rastreava rápido levava 429.
_PROXY_SALTOS = int(os.environ.get('PROXY_SALTOS', '2'))
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_PROXY_SALTOS, x_proto=1, x_host=1)

limiter = Limiter(get_remote_address, app=app, default_limits=["200 per minute"],
                  storage_uri="memory://")

# Buscadores verificados por DNS reverso (método que Google, Bing e Apple
# documentam) não entram no limite: 429 faz o Googlebot rastrear menos e
# tirar páginas do índice. Só GET/HEAD; user-agent sozinho não basta.
_BUSCADORES_DNS = {
    'googlebot': ('.googlebot.com', '.google.com', '.googleusercontent.com'),
    'google-inspectiontool': ('.googlebot.com', '.google.com'),
    'bingbot': ('.search.msn.com',),
    'adidxbot': ('.search.msn.com',),
    'applebot': ('.applebot.apple.com',),
}
_buscador_cache = {}   # ip -> (verificado, expira_em)
_dns_pool = None


def _dns_confere(ip, dominios):
    import socket
    try:
        host = socket.gethostbyaddr(ip)[0].lower().rstrip('.')
        if not host.endswith(dominios):
            return False
        # Confirma no sentido contrário: o nome tem que apontar de volta para o IP
        ips = {info[4][0] for info in socket.getaddrinfo(host, None)}
        return ip in ips
    except (OSError, UnicodeError):
        return False


def _buscador_verificado():
    if request.method not in ('GET', 'HEAD'):
        return False
    ua = (request.headers.get('User-Agent') or '').lower()
    dominios = next((d for nome, d in _BUSCADORES_DNS.items() if nome in ua), None)
    ip = request.remote_addr or ''
    if not dominios or not ip:
        return False
    agora = time.time()
    em_cache = _buscador_cache.get(ip)
    if em_cache and em_cache[1] > agora:
        return em_cache[0]
    global _dns_pool
    if _dns_pool is None:
        import concurrent.futures
        _dns_pool = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix='dns')
    try:
        ok = _dns_pool.submit(_dns_confere, ip, dominios).result(timeout=2)
    except Exception:
        ok = False   # DNS lento: segue com o limite normal desta vez
    if len(_buscador_cache) > 5000:
        _buscador_cache.clear()
    _buscador_cache[ip] = (ok, agora + (86400 if ok else 3600))
    return ok


limiter.request_filter(_buscador_verificado)

_saltos_conferidos = [0]


@app.before_request
def _conferir_saltos_do_proxy():
    """Nas 3 primeiras requisições após o boot, registra quantos valores o
    X-Forwarded-For trouxe (só a contagem, nenhum IP), para confirmar no log
    que PROXY_SALTOS bate com a cadeia real de proxies."""
    if _saltos_conferidos[0] >= 3 or request.path == '/health':
        return
    _saltos_conferidos[0] += 1
    xff = request.headers.get('X-Forwarded-For', '')
    valores = len([v for v in xff.split(',') if v.strip()])
    logger.info(f'proxy: X-Forwarded-For com {valores} valor(es); PROXY_SALTOS={_PROXY_SALTOS}')

import crescimento as _crescimento  # noqa: E402
import robos_ia as _robos_ia  # noqa: E402
import sequencias as _sequencias  # noqa: E402
# Ganchos preenchidos por rotas_crescimento.registrar (fim do arquivo)
_render_pagina_conteudo = _sitemaps_crescimento = _urls_crescimento = _props_evento_crescimento = None
_crescimento_blog = _ga4_compra = None
GA_MEASUREMENT_ID = (os.environ.get('GA4_MEASUREMENT_ID') or os.environ.get('GA_MEASUREMENT_ID')
                     or 'G-NGSNSF3SPM')

# --- Encriptação de credenciais sensíveis no DB ---
_ENCRYPTION_KEY = os.environ.get('ENCRYPTION_KEY', '')
_fernet = None
if _ENCRYPTION_KEY:
    try:
        _fernet = Fernet(_ENCRYPTION_KEY.encode() if len(_ENCRYPTION_KEY) == 44
                         else Fernet.generate_key())
        if len(_ENCRYPTION_KEY) != 44:
            logger.warning('ENCRYPTION_KEY invalida (deve ser 44 chars base64 Fernet)')
            _fernet = None
    except Exception:
        _fernet = None


def _encrypt_field(value: str) -> str:
    if not value or not _fernet:
        return value
    return 'ENC:' + _fernet.encrypt(value.encode()).decode()


def _decrypt_field(value: str) -> str:
    if not value or not _fernet or not value.startswith('ENC:'):
        return value or ''
    try:
        return _fernet.decrypt(value[4:].encode()).decode()
    except (InvalidToken, Exception):
        return value


_SENSITIVE_FIELDS = ('linkedin_password', 'smtp_password', 'resend_api_key', 'serper_api_key', 'brave_api_key', 'google_cse_key', 'oauth_refresh_token')


def _csrf_token():
    if '_csrf' not in session:
        session['_csrf'] = secrets.token_hex(16)
    return session['_csrf']


def _igual(a, b):
    """compare_digest em bytes: str com caractere fora do ASCII (vindo de URL,
    cabeçalho ou formulário) levantava TypeError e virava erro 500."""
    return _hmac.compare_digest(str(a or '').encode('utf-8'), str(b or '').encode('utf-8'))


def _servico_ok():
    """Chave de serviço do Prospecta (painel de crescimento dentro dele, 01/12/2026):
    cabeçalho X-Admin-Key = ADMIN_API_KEY (32+ caracteres), só no /admin/crescimento.
    Cabeçalho próprio não sai de outro site sem CORS, então dispensa o CSRF."""
    chave = os.environ.get('ADMIN_API_KEY', '').strip()
    return (len(chave) >= 32 and request.path.startswith('/admin/crescimento')
            and _igual(request.headers.get('X-Admin-Key', ''), chave))


def _check_csrf():
    """Valida CSRF em forms HTML (POST sem JSON content-type)."""
    if request.method not in ('POST', 'PUT', 'DELETE'):
        return
    if _servico_ok():
        return
    if request.content_type and 'json' in request.content_type:
        return
    if request.path.startswith('/webhook/'):
        return
    if request.path.startswith('/t/'):
        return
    if request.path == '/api/csp-report':   # o navegador manda application/csp-report, sem sessão útil
        return
    token = request.form.get('_csrf') or request.headers.get('X-CSRF-Token', '')
    # em bytes: compare_digest com str fora do ASCII levantava TypeError (500)
    if not token or not _igual(token, session.get('_csrf', '')):
        abort(403)


app.jinja_env.globals['csrf_token'] = _csrf_token
app.jinja_env.globals['no_uf'] = no_uf
app.jinja_env.globals['do_uf'] = do_uf


# --- Títulos e descrições no tamanho que o Google mostra ---------------------
# O resultado de busca corta o título em ~60 caracteres e a descrição em ~155.
# 314 de 408 páginas passavam disso (growth/diagnostico.md, seção 4).
TITULO_MAX = 60
DESCRICAO_MAX = 155
_SUFIXOS_MARCA = (' — TurboVenda Blog', ' | TurboVenda', ' — TurboVenda')


def _cortar(texto, limite):
    texto = ' '.join((texto or '').split())
    if len(texto) <= limite:
        return texto
    corte = texto[:limite - 1].rsplit(' ', 1)[0].rstrip(' ,;:-–—|(')
    return corte + '…'


def _cabe(opcoes, limite=TITULO_MAX):
    """A primeira opção que cabe no limite; se nenhuma couber, corta a última
    na palavra. As opções vão da mais completa para a mais curta."""
    opcoes = [' '.join(o.split()) for o in opcoes if o]
    for o in opcoes:
        if len(o) <= limite:
            return o
    return _cortar(opcoes[-1] if opcoes else '', limite)


def _titulo_seo(titulo):
    """Tira a marca do fim antes de cortar: a intenção vale mais que o nome."""
    titulo = ' '.join((titulo or '').split())
    opcoes = [titulo]
    for sufixo in _SUFIXOS_MARCA:
        if titulo.endswith(sufixo):
            opcoes.append(titulo[:-len(sufixo)])
    return _cabe(opcoes)


def _descricao_seo(descricao):
    return _cortar(descricao, DESCRICAO_MAX)


def _como_filtro(funcao):
    """Para `{% filter titulo_seo %}...{% endfilter %}`: conta os caracteres
    como o leitor vê (sem &amp;) e devolve já escapado, sem escapar duas vezes."""
    from markupsafe import Markup

    def filtro(valor):
        if isinstance(valor, Markup):
            return Markup.escape(funcao(valor.unescape()))
        return funcao(valor)
    return filtro


app.jinja_env.filters['titulo_seo'] = _como_filtro(_titulo_seo)
app.jinja_env.filters['descricao_seo'] = _como_filtro(_descricao_seo)
app.jinja_env.globals['cabe'] = _cabe

_SITE = 'https://www.turbovenda.com.br'
# TODO-VALIDAR: perfis oficiais (LinkedIn, Instagram, YouTube...) e CNPJ da
# empresa dona da marca. Vazios, não aparecem no JSON-LD (nada inventado).
MARCA = {
    'perfis': [p for p in os.environ.get('MARCA_PERFIS', '').split() if p.startswith('https://')],
    'cnpj': os.environ.get('MARCA_CNPJ', '').strip(),
}
app.jinja_env.globals['marca'] = MARCA
app.jinja_env.filters['data_br'] = lambda iso: (
    f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if isinstance(iso, str) and len(iso) >= 10 else iso)
app.jinja_env.filters['trilha_itens'] = lambda itens: [
    {'@type': 'ListItem', 'position': i, 'name': nome, 'item': _SITE + caminho}
    for i, (nome, caminho) in enumerate(itens, start=2)]


@app.before_request
def _sem_barra_no_final():
    """/precos/ dava 404; link externo com barra no fim agora chega à página."""
    caminho = request.path
    if (len(caminho) > 1 and caminho.endswith('/') and request.method in ('GET', 'HEAD')
            and not caminho.startswith(('/static/', '/vnc/'))):
        destino = caminho.rstrip('/') or '/'
        if request.query_string:
            destino += '?' + request.query_string.decode('latin-1')
        return redirect(destino, code=301)


import mimetypes  # noqa: E402
mimetypes.add_type('font/woff2', '.woff2')   # nem todo sistema conhece o tipo


@app.after_request
def _cache_das_fontes(resp):
    # Nome fixo e conteúdo que não muda: o navegador guarda por um ano
    if request.path.startswith('/static/fonts/'):
        resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return resp


@app.before_request
def _csrf_protect():
    _check_csrf()


_HOST_CANONICO = 'www.turbovenda.com.br'
_SEM_REDIRECT = ('/api/', '/webhook/', '/health', '/t/', '/oauth/')


@app.before_request
def _host_canonico():
    """Um domínio só para o Google: o endereço *.up.railway.app servia as
    mesmas páginas (conteúdo duplicado) e o domínio sem www, quando o DNS
    apontar, deve cair no www. Webhooks e API ficam de fora."""
    host = (request.host or '').split(':')[0].lower()
    if host == _HOST_CANONICO or not (
            host == 'turbovenda.com.br' or host.endswith('.up.railway.app')):
        return None
    if (request.method not in ('GET', 'HEAD')
            or request.path.startswith(_SEM_REDIRECT)):
        return None
    qs = request.query_string.decode('utf-8', 'ignore')
    return redirect(f'https://{_HOST_CANONICO}{request.path}'
                    + (f'?{qs}' if qs else ''), 301)


# CSP em duas camadas (QA-SEC-004): o que não quebra nada vale já; a política
# completa roda em Report-Only e as violações chegam em /api/csp-report
# (eventos 'csp_violation') para ajustar antes de passar a valer.
_CSP_VALENDO = "object-src 'none'; base-uri 'self'"
_CSP_RELATORIO = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://www.googletagmanager.com https://cdnjs.cloudflare.com "
    "https://sdk.mercadopago.com https://*.mercadopago.com https://*.mlstatic.com; "
    "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
    "font-src 'self' data: https://cdnjs.cloudflare.com; img-src 'self' data: https:; "
    "connect-src 'self' https://*.google-analytics.com https://*.googletagmanager.com "
    "https://*.mercadopago.com https://*.mercadolibre.com; "
    "frame-src https://www.youtube-nocookie.com https://*.mercadopago.com https://*.mercadolibre.com; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; report-uri /api/csp-report")
app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024   # não há upload; o nginx já corta em 1 MB


@app.after_request
def _set_security_headers(resp):
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    embed = request.path.startswith('/dados/') and '/embed/' in request.path
    if not embed:
        resp.headers['X-Frame-Options'] = 'SAMEORIGIN'
    resp.headers['Content-Security-Policy'] = (
        _CSP_VALENDO + ('' if embed else "; frame-ancestors 'self'"))
    if 'text/html' in (resp.content_type or ''):
        resp.headers['Content-Security-Policy-Report-Only'] = _CSP_RELATORIO
    resp.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    resp.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
    resp.headers.pop('Server', None)
    if request.is_secure:
        resp.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    return resp


@app.errorhandler(404)
def _not_found(e):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Não encontrado'}), 404
    return render_template('404.html'), 404


@app.errorhandler(429)
def _rate_limit_handler(e):
    return jsonify({'error': 'Muitas tentativas. Aguarde um momento.'}), 429


@app.errorhandler(500)
def _internal_error(e):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Erro interno'}), 500
    return render_template('500.html'), 500

DATABASE_URL = os.environ.get('DATABASE_URL', '')
if not DATABASE_URL:
    logger.critical('DATABASE_URL nao configurado — defina a variavel de ambiente')
    sys.exit(1)
if DATABASE_URL.startswith('psql://'):
    DATABASE_URL = 'postgresql://' + DATABASE_URL[7:]
elif DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = 'postgresql://' + DATABASE_URL[11:]
# Conexão direta ao Neon, sem o pooler (PgBouncer em modo transação): lá o
# "SET search_path TO emp_N" de um cliente fica na conexão do servidor e vaza
# para o próximo, e tabela do public era criada (e gravada) dentro de
# schema de cliente. O app já tem o próprio pool (abaixo) e o limite do Neon
# (901 conexões) sobra. Os robôs herdam a variável. DB_USAR_POOLER=1 desliga.
if os.environ.get('DB_USAR_POOLER') != '1' and re.search(r'@[^/@:]+-pooler\.', DATABASE_URL):
    DATABASE_URL = re.sub(r'(@[^/@:]+?)-pooler\.', r'\1.', DATABASE_URL, count=1)
    os.environ['DATABASE_URL'] = DATABASE_URL
    logger.info('banco: conexão direta ao Postgres (sem o pooler do Neon)')

_db_pool = None
try:
    # 8 threads do gunicorn + threads de fundo (medição, pSEO, IndexNow)
    _db_pool = psycopg2.pool.ThreadedConnectionPool(
        minconn=2, maxconn=20, dsn=DATABASE_URL,
        cursor_factory=psycopg2.extras.RealDictCursor)
except Exception as _pool_err:
    logger.warning(f'Pool de conexões falhou, usando fallback: {_pool_err}')

# Processos em background: {schema: {'busca': Popen, 'linkedin': Popen}}
_procs: dict = {}
_BOT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'robo_pili')
_BOT_SCRIPTS = {'busca': 'run_busca.py', 'linkedin': 'run_linkedin.py',
                'wa': 'run_full.py'}


# _procs some quando o worker do gunicorn reinicia, mas os robôs continuam
# rodando. O PID fica também em arquivo: sem isso o painel mostrava "parado",
# o cliente clicava em iniciar de novo e um segundo Chromium ficava na RAM.
def _bot_pid_path(schema: str, canal: str) -> str:
    return os.path.join(_BOT_DIR, 'pids',
                        f'{re.sub(r"[^A-Za-z0-9_]", "_", schema)}_{canal}.pid')


def _estado_pid(pid: int):
    """Estado do processo em /proc ('R', 'S', 'Z'...) ou None se não existe."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0]
    except (OSError, IndexError):
        return None


def _bot_pid(schema: str, canal: str):
    """PID do robô vivo, mesmo que outro worker o tenha iniciado."""
    p = _procs.get(schema, {}).get(canal)
    if p is not None:
        return p.pid if p.poll() is None else None
    try:
        with open(_bot_pid_path(schema, canal)) as f:
            pid = int(f.read().strip())
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            cmd = f.read().split(b'\0')
    except (OSError, ValueError):
        return None
    # PID reaproveitado por outro processo, ou robô já morto (zumbi)
    if (_BOT_SCRIPTS[canal].encode() not in cmd
            or schema.encode() not in cmd
            or _estado_pid(pid) in (None, 'Z')):
        return None
    return pid


def _matar_chromium_orfao() -> int:
    """O Playwright abre o Chromium num grupo de processos próprio. Se o
    driver morre sem fechá-lo, o navegador fica pendurado no PID 1 segurando
    centenas de MB de RAM — cobrados no Railway. Mata esses órfãos."""
    if not os.path.isdir('/proc'):
        return 0
    mortos = 0
    for d in os.listdir('/proc'):
        if not d.isdigit():
            continue
        try:
            with open(f'/proc/{d}/stat') as f:
                ppid = int(f.read().rsplit(')', 1)[1].split()[1])
            with open(f'/proc/{d}/cmdline', 'rb') as f:
                exe = os.path.basename(f.read().split(b'\0')[0])
        except (OSError, ValueError, IndexError):
            continue
        if ppid != 1 or exe not in (b'chrome', b'chromium', b'headless_shell'):
            continue
        for matar in (os.killpg, os.kill):
            try:
                matar(int(d), signal.SIGKILL)
            except OSError:
                pass
        mortos += 1
    if mortos:
        logger.warning(f'{mortos} Chromium órfão(s) encerrado(s)')
    return mortos


_ultima_varredura = 0.0


def _varrer_orfaos(intervalo: int = 600):
    global _ultima_varredura
    if time.time() - _ultima_varredura >= intervalo:
        _ultima_varredura = time.time()
        _matar_chromium_orfao()


def _parar_bot(schema: str, canal: str) -> bool:
    """Encerra o robô junto com o driver do Playwright e o x11vnc que ele
    abriu (mesmo grupo de processos). Retorna se havia robô rodando."""
    pid = _bot_pid(schema, canal)
    proc = _procs.get(schema, {}).get(canal)
    _procs.setdefault(schema, {})[canal] = None
    try:
        os.remove(_bot_pid_path(schema, canal))
    except OSError:
        pass
    if pid is None:
        return False
    if not hasattr(os, 'killpg'):  # Windows (dev local)
        if proc is not None:
            proc.terminate()
        return True
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        pass
    # Dá tempo do driver do Playwright fechar o Chromium direito
    for _ in range(50):
        if proc is not None:
            if proc.poll() is not None:
                break
        elif _estado_pid(pid) in (None, 'Z'):
            break
        time.sleep(0.2)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    if proc is not None:
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    time.sleep(0.5)
    _matar_chromium_orfao()
    return True


def _bot_log_path(schema: str, canal: str) -> str:
    """Um log por cliente: o arquivo único por canal mostrava no console de
    cada cliente as linhas dos outros (nomes de leads, termos, empresa)."""
    seguro = re.sub(r'[^A-Za-z0-9_]', '_', schema or 'sem_schema')
    return os.path.join(_BOT_DIR, 'logs', f'{canal}-{seguro}.log')


def _cortar_log(path: str, limite: int = 5 * 1024 * 1024,
                manter: int = 1024 * 1024):
    """Os logs dos robôs só crescem; acima do limite mantém só o final.
    O robô escreve em modo append, então segue gravando no fim novo."""
    try:
        if os.path.getsize(path) <= limite:
            return
        with open(path, 'rb') as f:
            f.seek(-manter, os.SEEK_END)
            fim = f.read()
        with open(path, 'wb') as f:
            f.write(fim[fim.find(b'\n') + 1:])
    except OSError:
        pass


def _ultimas_linhas(path: str, n: int) -> list:
    """Últimas n linhas sem carregar o arquivo inteiro na memória."""
    with open(path, 'rb') as f:
        pos = f.seek(0, os.SEEK_END)
        bloco = b''
        while pos > 0 and bloco.count(b'\n') <= n:
            passo = min(64 * 1024, pos)
            pos -= passo
            f.seek(pos)
            bloco = f.read(passo) + bloco
    return bloco.decode('utf-8', errors='replace').splitlines()[-n:]


# Worker novo (deploy ou restart do gunicorn): limpa navegadores sem dono.
# Só no Railway — em teste/dev local não mexe nos processos da máquina.
if os.environ.get('RAILWAY_ENVIRONMENT_ID'):
    _matar_chromium_orfao()

# Inicializa tabelas globais ao importar (gunicorn não chama __main__)
def _init_public_schema_safe():
    if not DATABASE_URL:
        return
    conn = None
    try:
        conn = psycopg2.connect(DATABASE_URL,
                                cursor_factory=psycopg2.extras.RealDictCursor)
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS users (
            id            BIGSERIAL PRIMARY KEY,
            email         TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            empresa_nome  TEXT,
            website       TEXT,
            descricao     TEXT,
            schema_name   TEXT UNIQUE,
            plano         TEXT DEFAULT 'trial',
            ativo         BOOLEAN DEFAULT TRUE,
            criado_em     TIMESTAMP DEFAULT NOW()
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS api_tokens (
            id        BIGSERIAL PRIMARY KEY,
            user_id   BIGINT REFERENCES users(id) ON DELETE CASCADE,
            token     TEXT UNIQUE NOT NULL,
            label     TEXT,
            ativo     BOOLEAN DEFAULT TRUE,
            criado_em TIMESTAMP DEFAULT NOW()
        )""")
        # Migrations planos/pagamentos
        for stmt in [
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "plano_expira TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "mp_customer_id TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "mp_subscription_id TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "utm_source TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "utm_medium TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "utm_campaign TEXT",
            """CREATE TABLE IF NOT EXISTS pagamentos (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES users(id),
                mp_payment_id TEXT,
                status TEXT,
                valor DECIMAL(10,2),
                plano TEXT,
                criado_em TIMESTAMP DEFAULT NOW()
            )""",
            # pSEO: dados cadastrais públicos (dados abertos CNPJ / Receita)
            """CREATE TABLE IF NOT EXISTS empresas_publicas (
                cnpj_basico    TEXT PRIMARY KEY,
                razao_social   TEXT,
                nome_fantasia  TEXT,
                municipio      TEXT,
                uf             TEXT,
                bairro         TEXT,
                cnae_principal TEXT,
                porte          TEXT,
                data_abertura  DATE,
                situacao       TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_emp_pub_cnae_uf_mun "
            "ON empresas_publicas (cnae_principal, uf, municipio)",
            "CREATE INDEX IF NOT EXISTS idx_emp_pub_uf_mun "
            "ON empresas_publicas (uf, municipio)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "trial_email_3d_sent BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
            "trial_email_expired_sent BOOLEAN DEFAULT FALSE",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_pagamentos_mp_id "
            "ON pagamentos (mp_payment_id)",
            # quando o plano foi liberado por este pagamento (uma vez só)
            "ALTER TABLE pagamentos ADD COLUMN IF NOT EXISTS aplicado_em TIMESTAMP",
            # atribuição (primeiro e último toque) e momento aha (1º lead com contato)
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS first_touch JSONB",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_touch JSONB",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS aha_em TIMESTAMPTZ",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS emails_marketing_off BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS indicado_por BIGINT",
            # teste grátis com cartão (experimento teste_cartao): a versão sorteada
            # no cadastro e a assinatura do Mercado Pago (preapproval) da conta
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS teste_cartao TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS mp_assinatura_id TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS mp_assinatura_status TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS mp_assinatura_valor NUMERIC(10,2)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS mp_assinatura_inicio TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS mp_assinatura_autorizada_em TIMESTAMP",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_mp_assinatura ON users (mp_assinatura_id)",
            # recuperação de senha (trazida da branch fix/robo-ativacao-seguranca, que
            # nunca entrou no master): só o hash do token, 1 hora, uso único
            """CREATE TABLE IF NOT EXISTS senha_reset (
                id          BIGSERIAL PRIMARY KEY,
                user_id     BIGINT REFERENCES users(id) ON DELETE CASCADE,
                token_hash  TEXT UNIQUE NOT NULL,
                expira_em   TIMESTAMP NOT NULL,
                usado_em    TIMESTAMP,
                criado_em   TIMESTAMP DEFAULT NOW()
            )""",
            # troca de senha derruba as outras sessões (QA-SEC-006)
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS sessao_versao INTEGER DEFAULT 0",
            # QA-SEC-009: token da API só como hash (SHA-256) + os 6 últimos para a
            # lista; os que existiam em texto puro são convertidos e apagados
            "ALTER TABLE api_tokens ADD COLUMN IF NOT EXISTS token_hash TEXT",
            "ALTER TABLE api_tokens ADD COLUMN IF NOT EXISTS token_final TEXT",
            "ALTER TABLE api_tokens ALTER COLUMN token DROP NOT NULL",
            """UPDATE api_tokens SET token_hash = encode(sha256(convert_to(token, 'UTF8')), 'hex'),
                                    token_final = RIGHT(token, 6), token = NULL
               WHERE token IS NOT NULL""",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_api_tokens_hash ON api_tokens (token_hash)",
        ]:
            # um commit por comando: antes, uma falha desfazia (rollback) também
            # as migrações anteriores da mesma subida
            try:
                c.execute(stmt)
                conn.commit()
            except Exception:
                conn.rollback()
        # Set users as pro
        c.execute("UPDATE users SET plano = 'pro' WHERE email IN ('suporte@pcmonitor.com.br', 'comercial1@pili.ind.br') AND plano != 'pro'")
        conn.commit()
    except Exception as e:
        logger.error(f'init_public_schema: {e}')
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

_init_public_schema_safe()


# =============================================================================
# DB HELPERS
# =============================================================================

try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    _TZ_BR = _ZoneInfo('America/Sao_Paulo')
except Exception:                       # tzdata ausente no container
    _TZ_BR = _dt.timezone(_dt.timedelta(hours=-3))


def _para_horario_brasil(v):
    """O servidor roda em UTC; a tela mostrava 3h a mais que o relogio.

    As colunas sao TIMESTAMP sem fuso e o NOW() grava UTC, entao aqui o
    valor e lido como UTC e convertido para o horario de Brasilia.
    """
    if v.tzinfo is None:
        v = v.replace(tzinfo=_dt.timezone.utc)
    return v.astimezone(_TZ_BR).strftime('%Y-%m-%d %H:%M:%S')


def _serialize_row(row: dict) -> dict:
    """Converte datetime e outros tipos não-serializáveis para string."""
    for k, v in row.items():
        if v is None:
            continue
        if isinstance(v, _dt.datetime):
            row[k] = _para_horario_brasil(v)
        elif not isinstance(v, (str, int, float, bool, list, dict)):
            row[k] = str(v)
    if 'nome_fantasia' in row:
        # Lead: não mostra contato que é lixo da coleta antiga
        # (press@google.com, telefone com DDD de outro estado)
        limpar_contatos(row)
    return row


def _safe_sql_name(name: str) -> bool:
    """Valida que um nome SQL contem apenas alfanumerico e underscore."""
    return bool(name) and bool(re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', name))


class _PooledConn:
    """Wrapper que devolve a conexão ao pool quando .close() é chamado."""
    __slots__ = ('_conn', '_pool')

    def __init__(self, conn, pool):
        self._conn = conn
        self._pool = pool

    def close(self):
        if self._conn is not None:
            try:
                self._conn.reset()
                self._pool.putconn(self._conn)
            except Exception:
                try:
                    self._pool.putconn(self._conn, close=True)
                except Exception:
                    pass
            self._conn = None

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __del__(self):
        # Rede de segurança: conexão esquecida aberta volta ao pool quando o
        # objeto some, em vez de ficar presa e encolher o pool para sempre
        try:
            self.close()
        except Exception:
            pass


def _conn(schema=None):
    conn = None
    if _db_pool:
        # O ThreadedConnectionPool falha na hora quando esgota. Com 8 threads
        # atendendo robôs de busca em paralelo, isso derrubava páginas de
        # empresas (4 mil erros em 4 dias). Espera uma conexão livre por
        # alguns segundos e, se não vier, abre uma conexão direta.
        for tentativa in range(40):
            try:
                conn = _PooledConn(_db_pool.getconn(), _db_pool)
                break
            except psycopg2.pool.PoolError:
                time.sleep(0.1)
        if conn is None:
            logger.warning('pool de conexões cheio: usando conexão direta')
    if conn is None:
        conn = psycopg2.connect(DATABASE_URL,
                                cursor_factory=psycopg2.extras.RealDictCursor)
    if schema:
        if not _safe_sql_name(schema):
            conn.close()
            raise ValueError(f'Schema invalido: {schema}')
        with conn.cursor() as c:
            c.execute(psql.SQL('SET search_path TO {}, public').format(
                psql.Identifier(schema)))
        conn.commit()
    return conn


def _init_public_schema():
    _init_public_schema_safe()


def _init_user_schema(schema: str):
    if not re.match(r'^emp_\d+$', schema):
        raise ValueError(f'Schema inválido: {schema}')
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute(psql.SQL('CREATE SCHEMA IF NOT EXISTS {}').format(psql.Identifier(schema)))
        c.execute('SET search_path TO %s, public', (schema,))
        c.execute("""CREATE TABLE IF NOT EXISTS empresas (
        id BIGSERIAL PRIMARY KEY, cnpj TEXT UNIQUE,
        razao_social TEXT, nome_fantasia TEXT, segmento TEXT,
        porte TEXT, funcionarios TEXT, endereco TEXT, cidade TEXT, estado TEXT,
        telefone TEXT, telefone2 TEXT, whatsapp TEXT, email TEXT,
        website TEXT, linkedin TEXT, instagram TEXT, fonte TEXT,
        score INTEGER DEFAULT 0, encontrado_em TIMESTAMP DEFAULT NOW(),
        status TEXT DEFAULT 'novo', demo_agendado TIMESTAMP,
        demo_status TEXT, email_enviado TIMESTAMP,
        observacoes TEXT
        )""")
        conn.commit()
        c.execute("""CREATE TABLE IF NOT EXISTS contatos (
            id BIGSERIAL PRIMARY KEY, empresa_id BIGINT REFERENCES empresas(id),
            nome TEXT, cargo TEXT, telefone TEXT, whatsapp TEXT,
            email TEXT, linkedin TEXT, decisor INTEGER DEFAULT 0
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS interacoes (
            id BIGSERIAL PRIMARY KEY, empresa_id BIGINT REFERENCES empresas(id),
            contato_id BIGINT REFERENCES contatos(id),
            canal TEXT, tipo TEXT, mensagem TEXT,
            enviado_em TIMESTAMP DEFAULT NOW(),
            respondeu INTEGER DEFAULT 0, resposta TEXT, respondido_em TIMESTAMP
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS leads_linkedin (
            id BIGSERIAL PRIMARY KEY, nome TEXT, cargo TEXT, empresa TEXT,
            url_perfil TEXT UNIQUE, termo_busca TEXT,
            status TEXT DEFAULT 'encontrado', encontrado_em TIMESTAMP DEFAULT NOW(),
            conexao_em TIMESTAMP, dm_enviada_em TIMESTAMP,
            respondeu INTEGER DEFAULT 0, ultima_resposta TEXT, demo_status TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS buscas (
            id BIGSERIAL PRIMARY KEY, termo TEXT, fonte TEXT,
            resultados INTEGER DEFAULT 0, executado_em TIMESTAMP DEFAULT NOW()
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS acoes_diarias (
            id BIGSERIAL PRIMARY KEY, data DATE DEFAULT CURRENT_DATE,
            tipo TEXT, quantidade INTEGER DEFAULT 0, UNIQUE(data, tipo)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS logs (
            id BIGSERIAL PRIMARY KEY, timestamp TIMESTAMP DEFAULT NOW(),
            tipo TEXT, mensagem TEXT, detalhes TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS atividades (
            id BIGSERIAL PRIMARY KEY,
            empresa_id BIGINT REFERENCES empresas(id) ON DELETE CASCADE,
            tipo TEXT,
            descricao TEXT,
            dados JSONB,
            criado_em TIMESTAMP DEFAULT NOW()
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS tarefas (
            id BIGSERIAL PRIMARY KEY,
            empresa_id BIGINT REFERENCES empresas(id) ON DELETE CASCADE,
            tipo TEXT,
            descricao TEXT,
            data_vencimento TIMESTAMP,
            concluida BOOLEAN DEFAULT FALSE,
            concluida_em TIMESTAMP,
            criado_em TIMESTAMP DEFAULT NOW()
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS execucao (
            id INTEGER PRIMARY KEY, status TEXT DEFAULT 'parado',
            ultima_execucao TIMESTAMP, modo TEXT DEFAULT 'busca'
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS bot_config (
            id           SERIAL PRIMARY KEY,
            empresa_nome TEXT, website TEXT, descricao TEXT,
            termos_busca JSONB DEFAULT '[]',
            linkedin_email TEXT, linkedin_password TEXT,
            linkedin_cargos JSONB DEFAULT '[]',
            msg_inicial TEXT,
            email_assunto_padrao TEXT,
            email_html_template TEXT,
            email_remetente TEXT,
            email_remetente_nome TEXT,
            resend_api_key TEXT,
            smtp_host TEXT, smtp_port INTEGER DEFAULT 587,
            smtp_user TEXT, smtp_password TEXT,
            serper_api_key TEXT,
            estados_atuacao JSONB DEFAULT '[]',
            horario_inicio INTEGER DEFAULT 9,
            horario_fim INTEGER DEFAULT 18,
            duracao_reuniao INTEGER DEFAULT 30,
            dias_semana TEXT DEFAULT '1,2,3,4,5',
            atualizado_em TIMESTAMP DEFAULT NOW()
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS agenda (
            id BIGSERIAL PRIMARY KEY,
            empresa_id BIGINT REFERENCES empresas(id) ON DELETE SET NULL,
            titulo TEXT NOT NULL,
            descricao TEXT,
            data_inicio TIMESTAMP NOT NULL,
            data_fim TIMESTAMP,
            tipo TEXT DEFAULT 'reuniao',
            local TEXT,
            concluido BOOLEAN DEFAULT FALSE,
            criado_em TIMESTAMP DEFAULT NOW()
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS sequencias (
            id BIGSERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            passos JSONB DEFAULT '[]',
            ativo BOOLEAN DEFAULT TRUE,
            criado_em TIMESTAMP DEFAULT NOW(),
            atualizado_em TIMESTAMP DEFAULT NOW()
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS sequencia_leads (
            id BIGSERIAL PRIMARY KEY,
            sequencia_id BIGINT REFERENCES sequencias(id) ON DELETE CASCADE,
            empresa_id BIGINT REFERENCES empresas(id) ON DELETE CASCADE,
            passo_atual INTEGER DEFAULT 0,
            proximo_envio TIMESTAMP,
            status TEXT DEFAULT 'ativo',
            iniciado_em TIMESTAMP DEFAULT NOW(),
            atualizado_em TIMESTAMP DEFAULT NOW(),
            UNIQUE(sequencia_id, empresa_id)
        )""")
        c.execute("INSERT INTO execucao (id) VALUES (1) ON CONFLICT DO NOTHING")
        conn.commit()
        # Migrations para schemas antigos
        for stmt in [
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS observacoes TEXT",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS wa_enviado TIMESTAMP",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS agenda_token TEXT",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS enriquecido BOOLEAN DEFAULT FALSE",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS enriquecido_em TIMESTAMP",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS natureza_juridica TEXT",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS situacao_cadastral TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_remetente TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_remetente_nome TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS resend_api_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_host TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_port INTEGER DEFAULT 587",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_user TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_password TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_verificado BOOLEAN DEFAULT FALSE",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS segmentos_evitar JSONB DEFAULT '[]'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS exigir_cnpj BOOLEAN DEFAULT FALSE",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS unipile_account_id TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS unipile_email TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_metodo TEXT DEFAULT 'global'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS oauth_provider TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS oauth_refresh_token TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS oauth_email TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dominio_proprio TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dominio_id TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dominio_verificado BOOLEAN DEFAULT FALSE",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS serper_api_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS brave_api_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS google_cse_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS google_cse_cx TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS horario_inicio INTEGER DEFAULT 9",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS horario_fim INTEGER DEFAULT 18",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS duracao_reuniao INTEGER DEFAULT 30",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dias_semana TEXT DEFAULT '1,2,3,4,5'",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS email_aberto TIMESTAMP",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS email_clicado TIMESTAMP",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS email_track_token TEXT",
            "ALTER TABLE contatos ADD COLUMN IF NOT EXISTS instagram TEXT",
            "ALTER TABLE contatos ADD COLUMN IF NOT EXISTS fonte TEXT",
        ]:
            try:
                c.execute(stmt)
            except Exception:
                conn.rollback()
        for idx in [
            "CREATE INDEX IF NOT EXISTS idx_empresas_email_track ON empresas (email_track_token) WHERE email_track_token IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_empresas_agenda_token ON empresas (agenda_token) WHERE agenda_token IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_empresas_status ON empresas (status)",
            "CREATE INDEX IF NOT EXISTS idx_contatos_empresa_decisor ON contatos (empresa_id, decisor)",
            "CREATE INDEX IF NOT EXISTS idx_sequencia_leads_proximo ON sequencia_leads (proximo_envio) WHERE status = 'ativo'",
        ]:
            try:
                c.execute(idx)
            except Exception:
                conn.rollback()
        conn.commit()
    finally:
        conn.close()


# =============================================================================
# AUTH HELPERS
# =============================================================================

def _hash_pw(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


def _verify_pw(pw: str, stored_hash: str) -> bool:
    """Verifica senha — suporta bcrypt e legacy SHA-256 (migra automaticamente)."""
    if stored_hash.startswith('$2'):
        return bcrypt.checkpw(pw.encode(), stored_hash.encode())
    return hashlib.sha256(pw.encode()).hexdigest() == stored_hash


_sessoes_cache = {}   # user_id -> (sessao_versao, ativo, quando)


def _sessao_valida(uid, versao):
    """Sessão de conta ativa e da versão atual. A troca de senha sobe
    users.sessao_versao e derruba as outras sessões (QA-SEC-006); conta
    desativada perde o acesso. Cache de 60 s; se o banco falhar, não derruba ninguém."""
    agora = time.time()
    v = _sessoes_cache.get(uid)
    if not v or agora - v[2] > 60:
        try:
            conn = _conn()
            try:
                c = conn.cursor()
                c.execute('SELECT sessao_versao, ativo FROM users WHERE id = %s', (uid,))
                r = c.fetchone()
            finally:
                conn.close()
        except Exception:
            return True
        v = ((r['sessao_versao'] or 0), bool(r['ativo']), agora) if r else (None, False, agora)
        _sessoes_cache[uid] = v
    return v[1] and v[0] == (versao or 0)


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' in session and not _sessao_valida(session['user_id'], session.get('sv', 0)):
            session.clear()
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'não autenticado'}), 401
            # Volta para onde ia depois do login (ex.: o pagamento aberto
            # pelo link de um e-mail), em vez de cair sempre no painel
            if request.method == 'GET':
                session['login_next'] = request.full_path.rstrip('?')
            return redirect(url_for('login'))
        # Teste vencido: toda página logada leva à tela de planos (com o
        # paywall_viewed e a origem), nunca a uma tela de bloqueio genérica.
        # Versão "com" do teste com cartão sem o cartão cadastrado: leva à tela
        # de cadastrar o cartão. As APIs seguem respondendo (o robô e a cota já
        # barram o que precisa).
        if (request.method == 'GET' and not request.path.startswith('/api/')
                and request.endpoint not in _SEM_BLOQUEIO and not session.get('admin_auth')):
            motivo = _bloqueio_painel(session['user_id'])
            if motivo == 'vencido':
                return redirect(url_for('trial_expirado', de=(request.endpoint or '')[:40]))
            if motivo == 'cartao':
                return redirect(url_for('teste_cartao'))
        return f(*args, **kwargs)
    return decorated


# Páginas logadas que nunca redirecionam para a tela de planos ou do cartão
_SEM_BLOQUEIO = frozenset({'trial_expirado', 'teste_cartao', 'teste_cartao_volta'})


def _utc_sem_fuso(valor):
    """(momento, agora) no mesmo referencial: UTC sem fuso se veio com fuso;
    senão o relógio do servidor (UTC em produção)."""
    if isinstance(valor, str):
        valor = _dt.datetime.fromisoformat(valor)
    if valor is not None and valor.tzinfo is not None:
        return valor.astimezone(_dt.timezone.utc).replace(tzinfo=None), _dt.datetime.utcnow()
    return valor, _dt.datetime.now()


def _bloqueio_painel(uid):
    """'vencido' (teste acabou e nunca pagou), 'cartao' (versão "com" do teste
    sem o cartão cadastrado) ou None. Sem cache: quem acabou de pagar ou de
    cadastrar o cartão entra no painel na hora."""
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT * FROM users WHERE id = %s', (uid,))
        r = c.fetchone()
    except Exception:
        return None   # banco fora: não tranca ninguém por engano
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    if not r:
        return None
    conta = dict(r)
    conta['plano_expira'], agora = _utc_sem_fuso(conta.get('plano_expira'))
    return _cartao.bloqueio(conta, agora)


def _info_teste(user):
    """Cabeçalho do teste grátis (dias que faltam e a oferta do 1º pagamento;
    no teste com cartão, a data e o valor da 1ª cobrança), ou None para quem
    não está num teste em andamento."""
    if not user or (user.get('plano') or 'trial') != 'trial' or not user.get('plano_expira'):
        return None
    expira, agora = _utc_sem_fuso(user['plano_expira'])
    segundos = (expira - agora).total_seconds()
    if segundos <= 0:
        return None
    try:
        oferta = not _ja_pagou(user['id'])
    except Exception:
        oferta = True
    # O banco grava em UTC; a data mostrada é a de Brasília (emails_funil._data_br)
    info = {'dias': max(1, math.ceil(segundos / 86400)), 'oferta': oferta,
            'expira': (expira - _dt.timedelta(hours=3)).strftime('%d/%m')}
    if user.get('mp_assinatura_status') == 'authorized':
        inicio = user.get('mp_assinatura_inicio') or expira
        info['cobranca'] = {'data': (inicio - _dt.timedelta(hours=3)).strftime('%d/%m'),
                            'valor': _oferta.reais(user.get('mp_assinatura_valor')
                                                   or MP_PLANOS[_cartao.PLANO]['valor'])}
    return info


def _destino_seguro(url):
    """Só caminho interno: nada de //outro-site ou http://... (open redirect)."""
    return (isinstance(url, str) and url.startswith('/')
            and not url.startswith('//') and '\\' not in url)


def get_current_user():
    uid = session.get('user_id')
    if not uid:
        return None
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT * FROM users WHERE id = %s AND ativo = TRUE', (uid,))
        row = c.fetchone()
        return dict(row) if row else None
    except Exception:
        return None
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


PLAN_LEAD_LIMITS = {
    'trial': 50,
    'starter': 500,
    'pro': None,       # ilimitado
    'enterprise': None  # ilimitado
}

# O Starter é vendido como "500 leads/mês" (landing, preços, llms.txt): a cota
# conta só os leads dos últimos 30 dias. No teste grátis, os 50 são do período todo.
PLANOS_COTA_MENSAL = {'starter'}


def _sql_leads_na_cota(plano):
    """COUNT dos leads que contam na cota: só os com algum contato (o lixo da
    coleta antiga, limpo em 03/11, enchia a cota e travava o robô) e, nos
    planos mensais, só os encontrados nos últimos 30 dias."""
    sql = ("SELECT COUNT(*) AS total FROM empresas "
           "WHERE (COALESCE(telefone, '') <> '' OR COALESCE(email, '') <> '' "
           "OR COALESCE(whatsapp, '') <> '')")
    if plano in PLANOS_COTA_MENSAL:
        sql += " AND encontrado_em >= NOW() - INTERVAL '30 days'"
    return sql

TRIAL_DAYS = 14

PLAN_FEATURES = {
    'trial':      {'email_massa': False, 'sequencias': False, 'api_tokens': False},
    'starter':    {'email_massa': True,  'sequencias': False, 'api_tokens': False},
    'pro':        {'email_massa': True,  'sequencias': True,  'api_tokens': True},
    'enterprise': {'email_massa': True,  'sequencias': True,  'api_tokens': True},
}


def _get_user_plano(uid=None):
    uid = uid or session.get('user_id')
    if not uid:
        return 'trial'
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT plano FROM users WHERE id = %s', (uid,))
        row = c.fetchone()
        return (row['plano'] if row else 'trial') or 'trial'
    except Exception:
        return 'trial'
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _check_feature(feature, uid=None):
    plano = _get_user_plano(uid)
    allowed = PLAN_FEATURES.get(plano, PLAN_FEATURES['trial'])
    if not allowed.get(feature, False):
        nomes = {'email_massa': 'Email em massa', 'sequencias': 'Sequências automáticas', 'api_tokens': 'API REST'}
        return False, f'{nomes.get(feature, feature)} não disponível no plano {plano}. Faça upgrade para desbloquear.'
    return True, ''


def _check_lead_limit(schema, uid=None):
    """Retorna (ok, msg). ok=True se pode inserir, False se atingiu limite."""
    uid = uid or session.get('user_id')
    if not uid:
        return True, ''
    # Admin logado = sem limite
    if session.get('admin_auth'):
        return True, ''
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT plano, plano_expira FROM users WHERE id = %s', (uid,))
        row = c.fetchone()
        plano = (row['plano'] if row else 'trial') or 'trial'
    except Exception:
        plano = 'trial'
        row = None
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    if row and row.get('plano_expira'):
        from datetime import datetime
        expira = row['plano_expira']
        if isinstance(expira, str):
            expira = datetime.fromisoformat(expira)
        if expira < datetime.now():
            if plano == 'trial':
                return False, f'Seu trial de {TRIAL_DAYS} dias expirou. Faça upgrade para continuar prospectando.'
            else:
                return False, f'Seu plano {plano} expirou. Renove para continuar prospectando.'
    limite = PLAN_LEAD_LIMITS.get(plano)
    if limite is None:
        return True, ''
    conn2 = None
    try:
        conn2 = _conn(schema)
        c2 = conn2.cursor()
        c2.execute(_sql_leads_na_cota(plano))
        total = c2.fetchone()['total']
    except Exception:
        return True, ''
    finally:
        if conn2:
            try:
                conn2.close()
            except Exception:
                pass
    if total >= limite:
        if plano in PLANOS_COTA_MENSAL:
            return False, (f'Limite de {limite} leads nos últimos 30 dias atingido no plano {plano}. '
                           'Faça upgrade para continuar.')
        return False, f'Limite de {limite} leads atingido no plano {plano}. Faça upgrade para continuar.'
    return True, ''


def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return jsonify({'error': 'Bearer token obrigatório'}), 401
        token = auth[7:]
        conn = None
        try:
            conn = _conn()
            c = conn.cursor()
            c.execute("""SELECT t.*, u.schema_name FROM api_tokens t
                         JOIN users u ON t.user_id = u.id
                         WHERE t.token_hash = %s AND t.ativo = TRUE AND u.ativo = TRUE""",
                      (hashlib.sha256(token.encode('utf-8')).hexdigest(),))
            row = c.fetchone()
            if not row:
                return jsonify({'error': 'token inválido'}), 401
            request.token_user = dict(row)
        except Exception as e:
            logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
        return f(*args, **kwargs)
    return decorated


# =============================================================================
# DB QUERIES
# =============================================================================

def get_stats(schema: str) -> dict:
    z = {'total_leads': 0, 'contactadas': 0, 'responderam': 0,
         'demos': 0, 'buscas_hoje': 0, 'emails_enviados': 0,
         'linkedin_total': 0, 'msgs_hoje': 0, 'qualificados': 0,
         'emails_abertos': 0, 'emails_clicados': 0}
    if not DATABASE_URL or not schema:
        return z
    conn = None
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('SELECT COUNT(*) AS n FROM empresas')
        z['total_leads'] = c.fetchone()['n']
        c.execute("SELECT COUNT(*) AS n FROM empresas "
                  "WHERE status IN ('contactada','respondeu','qualificado','convertido')")
        z['contactadas'] = c.fetchone()['n']
        c.execute("SELECT COUNT(*) AS n FROM empresas "
                  "WHERE status IN ('respondeu','qualificado','convertido')")
        z['responderam'] = c.fetchone()['n']
        c.execute("SELECT COUNT(*) AS n FROM empresas "
                  "WHERE status = 'qualificado' OR demo_status = 'confirmado'")
        z['demos'] = c.fetchone()['n']
        c.execute("SELECT COUNT(*) AS n FROM empresas "
                  "WHERE status = 'qualificado'")
        z['qualificados'] = c.fetchone()['n']
        c.execute("SELECT quantidade FROM acoes_diarias "
                  "WHERE data = CURRENT_DATE AND tipo = 'buscas'")
        r = c.fetchone()
        z['buscas_hoje'] = r['quantidade'] if r else 0
        c.execute("SELECT COUNT(*) AS n FROM empresas "
                  "WHERE email_enviado IS NOT NULL")
        z['emails_enviados'] = c.fetchone()['n']
        try:
            c.execute("SELECT COUNT(*) AS n FROM empresas "
                      "WHERE email_aberto IS NOT NULL")
            z['emails_abertos'] = c.fetchone()['n']
        except Exception:
            conn.rollback()
        try:
            c.execute("SELECT COUNT(*) AS n FROM empresas "
                      "WHERE email_clicado IS NOT NULL")
            z['emails_clicados'] = c.fetchone()['n']
        except Exception:
            conn.rollback()
        c.execute("SELECT COUNT(*) AS n FROM empresas "
                  "WHERE email_enviado::date = CURRENT_DATE")
        z['msgs_hoje'] = c.fetchone()['n']
        try:
            c.execute('SELECT COUNT(*) AS n FROM leads_linkedin')
            z['linkedin_total'] = c.fetchone()['n']
        except Exception as e:
            logger.error(f'stats/{schema} linkedin_total: {e}')
    except Exception as e:
        logger.error(f'stats/{schema}: {e}')
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    return z


def _fmt_tel(raw) -> str:
    """Padroniza telefone para (DD) XXXXX-XXXX. Não-BR/inválido mantém
    o original. Mesma lógica do formatTel() do frontend."""
    if not raw:
        return ''
    d = ''.join(ch for ch in str(raw) if ch.isdigit())
    if len(d) > 11 and d.startswith('55'):
        d = d[2:]
    if len(d) >= 2 and d[:2].isdigit() and int(d[:2]) >= 11:
        if len(d) == 11:
            return f'({d[:2]}) {d[2:7]}-{d[7:]}'
        if len(d) == 10:
            return f'({d[:2]}) {d[2:6]}-{d[6:]}'
    return str(raw)


def get_leads(schema: str, limite: int = 50, page: int = 1, per_page: int = 50) -> list:
    if not DATABASE_URL or not schema:
        return []
    per_page = max(1, min(per_page, 200))
    page = max(1, page)
    offset = (page - 1) * per_page
    conn = None
    try:
        conn = _conn(schema)
        c = conn.cursor()
        _sub = """(SELECT ct.nome || ' - ' || ct.cargo
                   FROM contatos ct WHERE ct.empresa_id = e.id AND ct.decisor = 1
                   LIMIT 1) AS _decisor,
                  (SELECT ct.linkedin FROM contatos ct
                   WHERE ct.empresa_id = e.id AND ct.decisor = 1
                   LIMIT 1) AS _decisor_linkedin,
                  (SELECT ct.instagram FROM contatos ct
                   WHERE ct.empresa_id = e.id AND ct.decisor = 1
                   LIMIT 1) AS _decisor_instagram"""
        _base = """e.id, e.nome_fantasia, e.whatsapp, e.telefone, e.email, e.score,
                   e.status, e.segmento, e.demo_status, e.cidade, e.estado,
                   e.encontrado_em, e.cnpj, e.razao_social, e.website,
                   e.linkedin, e.instagram, e.fonte, e.porte,
                   e.situacao_cadastral, e.enriquecido,
                   e.email_enviado, e.wa_enviado, e.observacoes"""
        def _exec():
            try:
                c.execute(
                    f"SELECT {_base}, e.email_aberto, e.email_clicado, {_sub}"
                    " FROM empresas e ORDER BY e.encontrado_em DESC"
                    " LIMIT %s OFFSET %s",
                    (per_page, offset))
            except Exception:
                conn.rollback()
                c.execute(
                    f"SELECT {_base}, NULL as email_aberto,"
                    f" NULL as email_clicado, {_sub}"
                    " FROM empresas e ORDER BY e.encontrado_em DESC"
                    " LIMIT %s OFFSET %s",
                    (per_page, offset))
        try:
            _exec()
        except Exception:
            # Auto-reparo: schema de tenant antigo sem as colunas novas.
            conn.rollback()
            for stmt in (
                "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS "
                "situacao_cadastral TEXT",
                "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS "
                "enriquecido BOOLEAN DEFAULT FALSE",
                "ALTER TABLE contatos ADD COLUMN IF NOT EXISTS instagram TEXT",
                "ALTER TABLE contatos ADD COLUMN IF NOT EXISTS fonte TEXT",
            ):
                try:
                    c.execute(stmt)
                    conn.commit()
                except Exception:
                    conn.rollback()
            _exec()
        rows = [_serialize_row(dict(r)) for r in c.fetchall()]
        return rows
    except Exception:
        # lista vazia e falha de schema ficam iguais pro frontend — por isso
        # o traceback completo vai pro log, senao o bug fica invisivel
        logger.exception('get_leads falhou (schema=%s)', schema)
        return []
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def get_logs(schema: str, limite: int = 60) -> list:
    if not DATABASE_URL or not schema:
        return []
    conn = None
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("SELECT tipo, mensagem, timestamp FROM logs ORDER BY timestamp DESC LIMIT %s", (limite,))
        rows = [_serialize_row(dict(r)) for r in c.fetchall()]
        return rows
    except Exception as e:
        logger.error(f'logs/{schema}: {e}')
        return []
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def get_bot_config(schema: str) -> dict:
    if not schema:
        return {}
    conn = None
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS bot_config (
            id           SERIAL PRIMARY KEY,
            empresa_nome TEXT, website TEXT, descricao TEXT,
            termos_busca JSONB DEFAULT '[]',
            linkedin_email TEXT, linkedin_password TEXT,
            linkedin_cargos JSONB DEFAULT '[]',
            msg_inicial TEXT,
            email_assunto_padrao TEXT,
            email_html_template TEXT,
            email_remetente TEXT,
            email_remetente_nome TEXT,
            resend_api_key TEXT,
            smtp_host TEXT, smtp_port INTEGER DEFAULT 587,
            smtp_user TEXT, smtp_password TEXT,
            serper_api_key TEXT,
            estados_atuacao JSONB DEFAULT '[]',
            horario_inicio INTEGER DEFAULT 9,
            horario_fim INTEGER DEFAULT 18,
            duracao_reuniao INTEGER DEFAULT 30,
            dias_semana TEXT DEFAULT '1,2,3,4,5',
            atualizado_em TIMESTAMP DEFAULT NOW()
        )""")
        conn.commit()
        c.execute('SELECT * FROM bot_config ORDER BY id DESC LIMIT 1')
        row = c.fetchone()
        conn.close()
        if not row:
            return {}
        result = _serialize_row(dict(row))
        for field in _SENSITIVE_FIELDS:
            if field in result and result[field]:
                result[field] = _decrypt_field(result[field])
        return result
    except Exception as e:
        import traceback
        traceback.print_exc()
        logger.error(f'bot_config/{schema}: {e}')
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        return {}


def _get_schema():
    user = get_current_user()
    if not user:
        abort(403)
    schema = user.get('schema_name')
    if not schema:
        schema = f'emp_{user["id"]}'
        conn = None
        try:
            conn = _conn()
            c = conn.cursor()
            c.execute('UPDATE users SET schema_name=%s WHERE id=%s',
                      (schema, user['id']))
            conn.commit()
        except Exception:
            logger.exception("Erro ao atualizar schema_name em _get_schema")
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
    return schema


def _proc_running(schema: str, canal: str) -> bool:
    return _bot_pid(schema, canal) is not None


# =============================================================================
# ROUTES — AUTH
# =============================================================================

@app.route('/login', methods=['GET', 'POST'])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    if session.get('user_id'):
        return redirect(url_for('dashboard'))
    if _destino_seguro(request.args.get('next')):
        session['login_next'] = request.args['next']
    error = None
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        pw = request.form.get('senha', '')
        conn = None
        try:
            conn = _conn()
            c = conn.cursor()
            c.execute('SELECT * FROM users WHERE email = %s AND ativo = TRUE', (email,))
            user = c.fetchone()
            conn.close()
            conn = None
            if user and _verify_pw(pw, user['password_hash']):
                session['user_id'] = user['id']
                session['sv'] = user.get('sessao_versao') or 0
                session.permanent = True
                # Migra hash SHA-256 legado para bcrypt
                if not user['password_hash'].startswith('$2'):
                    conn_up = None
                    try:
                        conn_up = _conn()
                        cu = conn_up.cursor()
                        cu.execute('UPDATE users SET password_hash=%s WHERE id=%s',
                                   (_hash_pw(pw), user['id']))
                        conn_up.commit()
                    except Exception:
                        logger.exception("Erro ao migrar hash bcrypt no login")
                    finally:
                        if conn_up:
                            try:
                                conn_up.close()
                            except Exception:
                                pass
                schema = user.get('schema_name') or f'emp_{user["id"]}'
                if not user.get('schema_name'):
                    c2 = None
                    try:
                        c2 = _conn()
                        cc = c2.cursor()
                        cc.execute('UPDATE users SET schema_name=%s WHERE id=%s',
                                   (schema, user['id']))
                        c2.commit()
                    except Exception:
                        logger.exception("Erro ao atualizar schema_name no login")
                    finally:
                        if c2:
                            try:
                                c2.close()
                            except Exception:
                                pass
                try:
                    _init_user_schema(schema)
                except Exception:
                    logger.exception("Erro ao inicializar schema no login")
                destino = session.pop('login_next', None)
                if _destino_seguro(destino):
                    return redirect(destino)
                return redirect(url_for('dashboard'))
            error = 'Email ou senha incorretos'
        except Exception as e:
            logger.exception("Erro no login")
            error = 'Erro interno. Tente novamente.'
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
    return render_template('login.html', error=error)


def _alvo_pseo(seg_slug, mun_slug):
    """Segmento × cidade de onde a pessoa veio (botões das páginas
    /empresas/<segmento>/<cidade>): {segmento, municipio, uf, n, ...} ou None."""
    seg = CNAE_POR_SLUG.get((seg_slug or '').strip()[:80])
    mun_slug = (mun_slug or '').strip()[:120]
    if not seg or not mun_slug:
        return None
    try:
        combo = _pseo_agg()['combos'].get((seg['slug'], mun_slug))
    except Exception:
        return None
    if not combo:
        return None
    try:
        contatos = _pseo_dados_combo(combo)['contatos']
    except Exception:
        contatos = 0
    return {'seg_slug': seg['slug'], 'mun_slug': mun_slug, 'segmento': seg['label'],
            'municipio': combo['municipio'], 'uf': combo['uf'], 'n': combo['n'],
            'contatos': contatos, 'combo': combo}


def _entregar_primeira_busca(schema, alvo):
    """Cadastro vindo de uma página de segmento x cidade: grava no painel da
    conta os contatos que a página prometeu (até 20, primeira_busca.selecionar),
    da base pública da Receita. Devolve quantos entraram."""
    if not alvo or not re.match(r'^emp_\d+$', schema or ''):
        return 0
    leads = _pseo_contatos(alvo['combo'])
    if not leads:
        return 0
    entrou = 0
    conn = _conn(schema)
    try:
        c = conn.cursor()
        for lead in leads:
            c.execute("""INSERT INTO empresas (cnpj, razao_social, nome_fantasia, segmento, porte,
                             endereco, cidade, estado, telefone, telefone2, email, fonte, score)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                         ON CONFLICT DO NOTHING RETURNING id""",
                      (lead['cnpj'], lead['razao_social'], lead['nome_fantasia'], lead['segmento'],
                       lead['porte'], lead['endereco'], lead['cidade'], lead['estado'],
                       lead['telefone'], lead['telefone2'], lead['email'], lead['fonte'], 0))
            entrou += 1 if c.fetchone() else 0
        c.execute("INSERT INTO logs (tipo, mensagem) VALUES ('busca', %s)",
                  (f"Primeira busca: {entrou} contatos de {alvo['segmento'].lower()} em "
                   f"{alvo['municipio']} - {alvo['uf']} da base pública da Receita Federal",))
        conn.commit()
    finally:
        conn.close()
    return entrou


_PADROES_ALVO = ('{seg} {loc} telefone email', 'empresas de {seg} {loc}',
                 '{seg} {loc} contato', '{seg} {loc} CNPJ contato', 'lista {seg} {loc}',
                 '{seg} {loc} endereco telefone', '{seg} {loc} quem somos',
                 'diretorio {seg} {loc}')


def _termos_do_alvo(alvo):
    """Termos para o robô começar exatamente pelas empresas da página de origem."""
    seg = alvo['segmento'].lower()
    locais = (f"{alvo['municipio']} {alvo['uf']}", alvo['municipio'])
    termos = [p.format(seg=seg, loc=loc) for loc in locais for p in _PADROES_ALVO]
    termos.append(f"{seg} {alvo['uf']} contato site:.com.br")
    return list(dict.fromkeys(termos))


@app.route('/cadastro', methods=['GET', 'POST'])
@limiter.limit("5 per minute", methods=["POST"])
def cadastro():
    if session.get('user_id'):
        return redirect(url_for('dashboard'))
    error = None
    fonte = request.form if request.method == 'POST' else request.args
    alvo = _alvo_pseo(fonte.get('alvo'), fonte.get('cidade'))
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        pw = request.form.get('senha', '')
        empresa = request.form.get('empresa_nome', '').strip()
        website = request.form.get('website', '').strip()
        segmento = request.form.get('segmento', '').strip()
        regiao = request.form.get('regiao', '').strip()
        utm_source = request.form.get('utm_source', '').strip() or None
        utm_medium = request.form.get('utm_medium', '').strip() or None
        utm_campaign = request.form.get('utm_campaign', '').strip() or None
        if not email or not pw or not empresa:
            error = 'Preencha todos os campos obrigatórios'
        elif not alvo and len(segmento) < 3:
            # sem isso o robô não liga (56% dos cadastros até 09/11/2026)
            error = 'Conte o que você vende e para quem: é daí que o robô tira as buscas'
        elif len(pw) < 6:
            error = 'Senha mínimo 6 caracteres'
        else:
            conn = None
            conn2 = None
            try:
                conn = _conn()
                c = conn.cursor()
                c.execute('SELECT id FROM users WHERE email = %s', (email,))
                if c.fetchone():
                    error = 'Email já cadastrado'
                else:
                    c.execute("""INSERT INTO users (email, password_hash, empresa_nome, website, plano_expira,
                                 utm_source, utm_medium, utm_campaign)
                                 VALUES (%s,%s,%s,%s, NOW() + INTERVAL '%s days', %s,%s,%s) RETURNING id""",
                              (email, _hash_pw(pw), empresa, website or None, TRIAL_DAYS,
                               utm_source, utm_medium, utm_campaign))
                    uid = c.fetchone()['id']
                    schema = f'emp_{uid}'
                    c.execute('UPDATE users SET schema_name=%s WHERE id=%s', (schema, uid))
                    conn.commit()
                    primeiro, ultimo = _toques_do_visitante()
                    # só os experimentos ligados (o desligado não sorteia ninguém)
                    experimentos_da_conta = {e: v for e in EXPERIMENTOS
                                             if (v := variante(e, registrar=False))}
                    versao_cartao = experimentos_da_conta.get('teste_cartao')
                    if versao_cartao:
                        try:
                            c.execute('UPDATE users SET teste_cartao = %s WHERE id = %s', (versao_cartao, uid))
                            conn.commit()
                        except Exception:
                            conn.rollback()
                            versao_cartao = None
                            logger.exception('cadastro: versão do teste com cartão não gravada')
                    indicou = next((q for q in (_quem_indicou((t or {}).get('in'))
                                                for t in (ultimo, primeiro)) if q and q != uid), None)
                    try:
                        c.execute('UPDATE users SET first_touch=%s, last_touch=%s, indicado_por=%s WHERE id=%s',
                                  (psycopg2.extras.Json(primeiro) if primeiro else None,
                                   psycopg2.extras.Json(ultimo) if ultimo else None, indicou, uid))
                        conn.commit()
                        if indicou:
                            _evento('referral_signup', uid, indicado_por=indicou)
                    except Exception:
                        conn.rollback()
                        logger.exception('cadastro: atribuição não gravada')
                    _evento('signup_completed', uid, alvo=(alvo or {}).get('seg_slug', ''),
                            cidade=(alvo or {}).get('mun_slug', ''), utm_source=utm_source or '',
                            entrada=(primeiro or {}).get('lp', ''), origem=(primeiro or {}).get('ref', ''),
                            experimentos=experimentos_da_conta)
                    conn.close()
                    conn = None
                    _init_user_schema(schema)
                    conn2 = _conn(schema)
                    c2 = conn2.cursor()
                    _REGIAO_UFS = {
                        'sul': ['PR', 'SC', 'RS'],
                        'sudeste': ['SP', 'RJ', 'MG', 'ES'],
                        'centro-oeste': ['GO', 'MT', 'MS', 'DF'],
                        'nordeste': ['BA', 'PE', 'CE', 'MA', 'RN', 'PB', 'AL', 'SE', 'PI'],
                        'norte': ['AM', 'PA', 'TO', 'RO', 'AC', 'RR', 'AP'],
                    }
                    estados_atuacao = []
                    if regiao == 'brasil_todo':
                        for ufs in _REGIAO_UFS.values():
                            estados_atuacao.extend(ufs)
                    elif regiao in _REGIAO_UFS:
                        estados_atuacao = _REGIAO_UFS[regiao]
                    # Veio de uma página de empresas: o robô já começa por elas
                    termos = _termos_do_alvo(alvo) if alvo else []
                    if alvo:
                        estados_atuacao = [alvo['uf']]
                    c2.execute("""INSERT INTO bot_config (empresa_nome, website, descricao, termos_busca, estados_atuacao)
                                  VALUES (%s,%s,%s,%s,%s)""",
                               (empresa, website or None,
                                segmento or None,
                                psycopg2.extras.Json(termos),
                                psycopg2.extras.Json(estados_atuacao)))
                    conn2.commit()
                    # Veio do botão "Baixe 20 contatos grátis": a primeira busca
                    # é entregue aqui, da base pública (ciclo tv-paginas-vendedor)
                    entregues = 0
                    if alvo:
                        try:
                            entregues = _entregar_primeira_busca(schema, alvo)
                        except Exception:
                            logger.exception('cadastro: primeira busca não entregue')
                        if entregues:
                            _evento('primeira_busca_entregue', uid, alvo=alvo['seg_slug'],
                                    cidade=alvo['mun_slug'], contatos=entregues)
                    # Com alvo ou "o que vende" preenchido, o robô já sai buscando
                    # (antes só ligava ao abrir o painel ou salvar a configuração)
                    if termos or segmento:
                        _ligar_robo_primeira_vez_ao_fundo(schema, apos_entrega=bool(entregues))
                    session['user_id'] = uid
                    session['sv'] = 0
                    session['just_registered'] = True
                    if entregues:
                        session['primeira_entrega'] = {
                            'n': entregues, 'segmento': alvo['segmento'],
                            'municipio': alvo['municipio'], 'uf': alvo['uf']}
                    if versao_cartao == _cartao.VERSOES[1]:
                        # versão "com" do teste: cadastra o cartão antes do painel
                        return redirect(url_for('teste_cartao'))
                    if entregues:
                        return redirect(url_for('dashboard'))
                    return redirect(url_for('config_page'))
            except Exception as e:
                logger.error(f'cadastro: {e}')
                error = 'Erro interno. Tente novamente.'
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if conn2:
                    try:
                        conn2.close()
                    except Exception:
                        pass
    return render_template('register.html', error=error, alvo=alvo, ga_id=GA_MEASUREMENT_ID,
                           exp_cartao=variante('teste_cartao'), cartao=_texto_cartao(None))


@app.route('/admin/users')
def admin_users():
    if not session.get('admin_auth'):
        return jsonify({'error': 'unauthorized'}), 401
    admin_key = os.environ.get('ADMIN_KEY', '')
    if not admin_key:
        return jsonify({'error': 'unauthorized'}), 401
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT id, email, empresa_nome, plano, ativo, criado_em FROM users ORDER BY id')
        users = c.fetchall()
        for u in users:
            if u.get('criado_em'):
                u['criado_em'] = str(u['criado_em'])
        return jsonify(users)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('landing'))


# --- Esqueci minha senha ----------------------------------------------------
# Não existia: quem esquecia a senha (e a sessão morria em 8h) não voltava
# mais. Token aleatório, só o hash no banco, vale 1 hora, uso único.

def _enviar_link_senha(email):
    """Gera o token e manda o link. Roda em thread: a tela responde sempre
    igual e no mesmo tempo, exista ou não a conta."""
    conn = None
    token = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT id FROM users WHERE email = %s AND ativo = TRUE',
                  (email,))
        user = c.fetchone()
        if not user:
            return
        # Um pedido a cada 2 min por conta: ninguém enche a caixa de alguém
        c.execute("""SELECT 1 FROM senha_reset WHERE user_id = %s
                     AND criado_em > NOW() - INTERVAL '2 minutes'""",
                  (user['id'],))
        if c.fetchone():
            return
        token = secrets.token_urlsafe(32)
        # O link novo invalida os anteriores
        c.execute('UPDATE senha_reset SET usado_em = NOW() '
                  'WHERE user_id = %s AND usado_em IS NULL', (user['id'],))
        c.execute("""INSERT INTO senha_reset (user_id, token_hash, expira_em)
                     VALUES (%s, %s, NOW() + INTERVAL '1 hour')""",
                  (user['id'], _contas.hash_token(token)))
        conn.commit()
    except Exception:
        logger.exception('esqueci-senha: falha ao gerar o token')
        return
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    link = f'{_url_app()}/redefinir-senha/{token}'
    _send_system_email(email, 'Criar uma nova senha no TurboVenda',
                       _contas.html_redefinir_senha(link))


def _token_senha_valido(token):
    """Registro do token se ele existe, não foi usado e não venceu."""
    if not token or len(token) > 200:
        return None
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute("""SELECT id, user_id FROM senha_reset
                     WHERE token_hash = %s AND usado_em IS NULL
                       AND expira_em > NOW()""", (_contas.hash_token(token),))
        return c.fetchone()
    except Exception:
        logger.exception('redefinir-senha: falha ao validar o token')
        return None
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/esqueci-senha', methods=['GET', 'POST'])
@limiter.limit("5 per minute;20 per hour", methods=["POST"])
def esqueci_senha():
    enviado = False
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if email and len(email) <= 254 and '@' in email:
            threading.Thread(target=_enviar_link_senha, args=(email,),
                             daemon=True).start()
        # Mesma resposta sempre: não revela se o e-mail tem conta
        enviado = True
    return render_template('esqueci_senha.html', enviado=enviado)


@app.route('/redefinir-senha/<token>')
def redefinir_senha_link(token):
    """Link do e-mail. Guarda o token na sessão e tira da URL, para ele não
    ficar no histórico, no Referer nem no registro de páginas visitadas."""
    session['reset_token'] = (token or '')[:200]
    return redirect(url_for('redefinir_senha'))


@app.route('/redefinir-senha', methods=['GET', 'POST'])
@limiter.limit("10 per minute", methods=["POST"])
def redefinir_senha():
    token = session.get('reset_token') or ''
    if not _token_senha_valido(token):
        session.pop('reset_token', None)
        return render_template('redefinir_senha.html', invalido=True,
                               error=None)
    error = None
    if request.method == 'POST':
        pw = request.form.get('senha', '')
        pw2 = request.form.get('senha2', '')
        if len(pw) < 6:
            error = 'A senha precisa ter pelo menos 6 caracteres.'
        elif pw != pw2:
            error = 'As duas senhas não são iguais.'
        else:
            conn = None
            try:
                conn = _conn()
                c = conn.cursor()
                # Usa o token uma vez só, mesmo com dois envios ao mesmo tempo
                c.execute("""UPDATE senha_reset SET usado_em = NOW()
                             WHERE token_hash = %s AND usado_em IS NULL
                               AND expira_em > NOW()
                             RETURNING user_id""",
                          (_contas.hash_token(token),))
                row = c.fetchone()
                if row:
                    c.execute('UPDATE users SET password_hash = %s, '
                              'sessao_versao = COALESCE(sessao_versao, 0) + 1 '
                              'WHERE id = %s', (_hash_pw(pw), row['user_id']))
                    _sessoes_cache.pop(row['user_id'], None)
                    c.execute('UPDATE senha_reset SET usado_em = NOW() '
                              'WHERE user_id = %s AND usado_em IS NULL',
                              (row['user_id'],))
                    conn.commit()
                    session.pop('reset_token', None)
                    session.pop('user_id', None)
                    return redirect(url_for('login', senha='ok'))
                conn.rollback()
                session.pop('reset_token', None)
                return render_template('redefinir_senha.html', invalido=True,
                                       error=None)
            except Exception:
                logger.exception('redefinir-senha: falha ao trocar a senha')
                error = 'Erro interno. Tente de novo.'
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
    return render_template('redefinir_senha.html', invalido=False, error=error)


# =============================================================================
# ROUTES — PÁGINAS
# =============================================================================

BLOG_POSTS = [
    {
        'slug': 'como-prospectar-clientes-b2b',
        'titulo': 'Como Prospectar Clientes B2B em 2026: Guia Completo',
        'desc': 'Aprenda as melhores estratégias de prospecção B2B: outbound, inbound, automação com IA e ferramentas para gerar leads qualificados.',
        'keywords': 'prospecção B2B, como prospectar clientes, geração de leads B2B, vendas B2B',
        'data': '2026-03-15',
        'tempo': '8 min',
        'conteudo': """
<p>A prospecção B2B é o processo de identificar e abordar potenciais clientes empresariais. Em 2026, as empresas que prosperam são as que combinam <strong>tecnologia com personalização</strong>.</p>

<h2>O que é prospecção B2B?</h2>
<p>Prospecção B2B (Business-to-Business) é a busca ativa por empresas que podem se beneficiar do seu produto ou serviço. Diferente do B2C, o ciclo de vendas é mais longo, envolve múltiplos decisores e exige abordagens mais consultivas.</p>

<h2>As 5 melhores estratégias de prospecção B2B</h2>

<h3>1. Prospecção Outbound com IA</h3>
<p>A <a href="/blog/prospecao-outbound-guia">prospecção outbound</a> evoluiu. Em vez de ligar para listas frias, ferramentas de IA como o <strong>TurboVenda</strong> identificam empresas que se encaixam no seu perfil ideal de cliente (ICP) automaticamente, coletando dados como telefone, e-mail, CNPJ e porte da empresa.</p>

<h3>2. E-mail Marketing B2B Personalizado</h3>
<p>E-mails genéricos têm taxa de abertura de 5%. E-mails personalizados com o nome da empresa, setor e dor específica chegam a <strong>35% de abertura</strong>. A chave é usar dados do lead para criar mensagens relevantes. Veja <a href="/blog/email-marketing-b2b-templates">5 templates de e-mail B2B prontos</a>.</p>

<h3>3. LinkedIn como canal de prospecção</h3>
<p>O LinkedIn concentra 80% dos leads B2B gerados em redes sociais. Conecte-se com decisores, publique conteúdo de valor e use mensagens diretas para iniciar conversas.</p>

<h3>4. Indicações e parcerias estratégicas</h3>
<p>Clientes satisfeitos são sua melhor fonte de novos leads. Crie um programa de indicação estruturado com incentivos claros.</p>

<h3>5. Marketing de conteúdo (Inbound)</h3>
<p>Blog posts, webinars e materiais ricos atraem leads que já estão pesquisando soluções. O custo por lead do inbound é 62% menor que o outbound tradicional.</p>

<h2>Como automatizar a prospecção B2B</h2>
<p>A automação elimina tarefas repetitivas e permite que sua equipe foque no que importa: vender. Um CRM com prospecção automática como o TurboVenda faz o trabalho de pesquisar empresas, coletar contatos e até enviar a primeira abordagem — tudo no piloto automático.</p>

<h2>Métricas essenciais de prospecção</h2>
<ul>
<li><strong>Taxa de resposta:</strong> quantos leads respondem sua abordagem (meta: &gt;10%)</li>
<li><strong>Taxa de conversão:</strong> quantos viram oportunidades reais (meta: &gt;3%)</li>
<li><strong>Custo por lead (CPL):</strong> quanto você gasta para gerar cada lead</li>
<li><strong>Tempo médio de ciclo:</strong> dias entre primeiro contato e fechamento</li>
</ul>

<h2>Conclusão</h2>
<p>A prospecção B2B em 2026 exige um mix de tecnologia e toque humano. Automatize a pesquisa e a abordagem inicial, mas mantenha a personalização nas interações. Ferramentas como o TurboVenda permitem que mesmo equipes pequenas prospectem como grandes empresas. Saiba também <a href="/blog/como-encontrar-clientes-pela-internet">6 formas de encontrar clientes pela internet</a> e como montar um <a href="/blog/pipeline-de-vendas-como-montar">pipeline de vendas eficiente</a>.</p>
"""
    },
    {
        'slug': 'automacao-comercial-guia-completo',
        'titulo': 'Automação Comercial: Como Vender Mais Gastando Menos',
        'desc': 'Descubra como a automação comercial com IA pode multiplicar suas vendas B2B. Guia prático com exemplos reais e ferramentas.',
        'keywords': 'automação comercial, automação de vendas, CRM automático, robô de vendas',
        'data': '2026-03-20',
        'tempo': '7 min',
        'conteudo': """
<p>A automação comercial não é mais luxo de grandes empresas. Com as ferramentas certas, qualquer equipe de vendas pode automatizar tarefas repetitivas e focar no fechamento.</p>

<h2>O que é automação comercial?</h2>
<p>É o uso de tecnologia para executar tarefas de vendas automaticamente: desde a busca por leads até o envio de e-mails de follow-up, passando pela organização do pipeline.</p>

<h2>O que você pode automatizar hoje</h2>

<h3>Prospecção de leads</h3>
<p>Em vez de pesquisar manualmente no Google, um robô de prospecção busca empresas por segmento, cidade e palavras-chave, coletando nome, telefone, e-mail e CNPJ automaticamente.</p>

<h3>Primeiro contato (e-mail e WhatsApp)</h3>
<p>Com templates inteligentes gerados por IA, cada mensagem é personalizada com o nome da empresa e uma proposta de valor específica para o segmento do lead.</p>

<h3>Follow-up automático</h3>
<p>70% das vendas B2B acontecem após o 5º contato. Sequências automáticas garantem que nenhum lead seja esquecido, com intervalos programados entre cada mensagem.</p>

<h3>Pipeline e CRM</h3>
<p>Leads se movem automaticamente pelo <a href="/blog/pipeline-de-vendas-como-montar">funil de vendas</a> conforme interagem: abriu e-mail → "Interessado", respondeu → "Em negociação", agendou reunião → "Qualificado".</p>

<h2>ROI da automação comercial</h2>
<p>Empresas que implementam automação comercial reportam em média:</p>
<ul>
<li><strong>3x mais leads</strong> gerados por vendedor</li>
<li><strong>40% menos tempo</strong> em tarefas administrativas</li>
<li><strong>25% aumento</strong> na taxa de conversão</li>
<li><strong>50% redução</strong> no custo por lead</li>
</ul>

<h2>Como começar</h2>
<p>O TurboVenda combina prospecção automática + CRM + envio de e-mails e WhatsApp em uma única plataforma. Configure seu perfil de cliente ideal, ative o robô e comece a receber leads qualificados em minutos.</p>
"""
    },
    {
        'slug': 'crm-para-pequenas-empresas',
        'titulo': 'CRM para Pequenas Empresas: Por Que Você Precisa de Um',
        'desc': 'Descubra por que um CRM é essencial para pequenas empresas e como escolher o ideal. Comparativo de funcionalidades e preços.',
        'keywords': 'CRM pequenas empresas, CRM barato, CRM simples, software de vendas PME',
        'data': '2026-03-25',
        'tempo': '6 min',
        'conteudo': """
<p>Se você ainda controla seus clientes em planilhas, está perdendo vendas. Um CRM (Customer Relationship Management) organiza seus contatos, automatiza tarefas e mostra exatamente onde cada negociação está.</p>

<h2>Sinais de que você precisa de um CRM</h2>
<ul>
<li>Leads se perdem entre planilhas e e-mails</li>
<li>Você não sabe quantos clientes estão em cada etapa do funil</li>
<li>Follow-ups são esquecidos com frequência</li>
<li>Não há histórico centralizado de conversas com clientes</li>
<li>Relatórios de vendas levam horas para serem montados</li>
</ul>

<h2>O que um bom CRM para PME precisa ter</h2>

<h3>Pipeline visual (Kanban)</h3>
<p>Visualize todas as suas negociações em colunas: Novo Lead → Contatado → Interessado → Proposta → Fechado. Arraste e solte para mover leads entre etapas.</p>

<h3>Integração com e-mail e WhatsApp</h3>
<p>Envie mensagens diretamente do CRM sem alternar entre aplicativos. Todo histórico de comunicação fica registrado no perfil do cliente.</p>

<h3>Automação de tarefas</h3>
<p>Lembretes de follow-up, e-mails automáticos, atribuição de leads — quanto menos trabalho manual, mais tempo para vender.</p>

<h3>Relatórios simples</h3>
<p>Dashboard com métricas essenciais: leads gerados, taxa de conversão, receita por período. Sem complicação.</p>

<h2>CRM + Prospecção: a combinação perfeita</h2>
<p>A maioria dos CRMs para PME só organiza leads que você já tem. O TurboVenda vai além: ele <strong>encontra novos leads automaticamente</strong> e já coloca no seu <a href="/blog/pipeline-de-vendas-como-montar">pipeline</a> pronto para abordar. É CRM e prospecção numa única ferramenta, a partir de R$0/mês. Entenda melhor <a href="/blog/o-que-e-crm-para-que-serve">o que é CRM e para que serve</a>.</p>
"""
    },
    {
        'slug': 'como-gerar-leads-qualificados',
        'titulo': 'Como Gerar Leads Qualificados: 7 Estratégias Práticas',
        'desc': 'Aprenda 7 estratégias comprovadas para gerar leads B2B qualificados sem gastar fortunas com marketing. Técnicas gratuitas e pagas.',
        'keywords': 'gerar leads qualificados, geração de leads, captar clientes, leads B2B qualificados',
        'data': '2026-03-28',
        'tempo': '9 min',
        'conteudo': """
<p>Quantidade sem qualidade é desperdício. O segredo não é gerar mais leads, mas gerar leads que realmente têm potencial de compra. Veja 7 estratégias práticas.</p>

<h2>O que é um lead qualificado?</h2>
<p>Um lead qualificado é uma empresa ou pessoa que:</p>
<ul>
<li>Tem o <strong>perfil</strong> do seu cliente ideal (porte, segmento, localização)</li>
<li>Tem a <strong>necessidade</strong> que seu produto resolve</li>
<li>Tem <strong>orçamento</strong> para investir</li>
<li>Tem <strong>autoridade</strong> para tomar a decisão de compra</li>
</ul>

<h2>7 estratégias para gerar leads qualificados</h2>

<h3>1. Defina seu ICP (Ideal Customer Profile)</h3>
<p>Antes de prospectar, saiba exatamente quem você busca: segmento, porte, faturamento, localização, cargo do decisor. Quanto mais específico, mais qualificados serão seus leads.</p>

<h3>2. Use dados públicos a seu favor</h3>
<p>CNPJ, Receita Federal, sites de empresas — há uma mina de informações públicas. Ferramentas como o TurboVenda cruzam essas fontes automaticamente para enriquecer cada lead.</p>

<h3>3. Segmente por dor, não por demografia</h3>
<p>Em vez de "empresas de 10-50 funcionários", pense em "empresas que provavelmente sofrem com [problema que você resolve]". A abordagem muda completamente.</p>

<h3>4. Crie conteúdo que atrai decisores</h3>
<p>Um artigo sobre "Como reduzir custos operacionais em 30%" atrai gerentes e diretores. Um post genérico sobre seu produto atrai curiosos. Foque em conteúdo que resolve problemas reais.</p>

<h3>5. Automatize a qualificação</h3>
<p>Use critérios automáticos para classificar leads: empresa com site = +10 pontos, tem telefone = +5, segmento alvo = +20. Foque nos leads com maior pontuação.</p>

<h3>6. Sequências de e-mail multi-toque</h3>
<p>Um único e-mail converte 2%. Uma sequência de 5 e-mails converte 15%. Cada mensagem deve agregar valor e criar urgência progressiva.</p>

<h3>7. Peça indicações sistematicamente</h3>
<p>Após cada venda fechada, peça 3 indicações. Leads indicados convertem 4x mais que leads frios.</p>

<h2>Ferramenta certa faz diferença</h2>
<p>O TurboVenda automatiza as estratégias 1, 2, 5 e 6 em uma única plataforma. Configure seu ICP, ative o robô e receba leads qualificados no seu <a href="/blog/pipeline-de-vendas-como-montar">pipeline</a> todos os dias. Veja também <a href="/blog/como-encontrar-clientes-pela-internet">6 formas de encontrar clientes pela internet</a>.</p>
"""
    },
    {
        'slug': 'email-marketing-b2b-templates',
        'titulo': 'E-mail Marketing B2B: 5 Templates que Convertem',
        'desc': 'Templates prontos de e-mail B2B para prospecção, follow-up e reengajamento. Copie, personalize e envie. Taxas de conversão reais.',
        'keywords': 'email marketing B2B, templates email comercial, email de prospecção, cold email',
        'data': '2026-04-01',
        'tempo': '7 min',
        'conteudo': """
<p>O e-mail ainda é o canal B2B com melhor ROI: R$36 para cada R$1 investido. Mas só funciona com a mensagem certa. Aqui estão 5 templates testados e aprovados.</p>

<h2>Regras de ouro do e-mail B2B</h2>
<ul>
<li><strong>Assunto curto</strong> (máx. 50 caracteres) — personalizado com nome da empresa</li>
<li><strong>Primeira linha</strong> mostra que você pesquisou sobre a empresa</li>
<li><strong>Proposta de valor</strong> clara em uma frase</li>
<li><strong>CTA único</strong> — uma pergunta ou ação, não três</li>
<li><strong>Assinatura profissional</strong> com cargo e telefone</li>
</ul>

<h2>Template 1: Primeiro contato</h2>
<p><em>Assunto: {Nome da empresa} + [benefício principal]</em></p>
<p>Olá {Nome},<br>Vi que a {Empresa} atua com {segmento} em {cidade}. Empresas desse setor costumam enfrentar [dor comum]. Nós ajudamos empresas como a {Empresa concorrente} a resolver isso, gerando [resultado específico]. Vale uma conversa de 15 min esta semana?</p>

<h2>Template 2: Follow-up (3 dias depois)</h2>
<p><em>Assunto: Re: {assunto anterior}</em></p>
<p>{Nome}, sei que a rotina é corrida. Só queria reforçar: temos ajudado empresas de {segmento} a {resultado}. Se fizer sentido, posso mostrar em 10 minutos como funciona. Qual o melhor horário?</p>

<h2>Template 3: Prova social</h2>
<p><em>Assunto: Como {empresa similar} conseguiu {resultado}</em></p>
<p>Olá {Nome},<br>A {empresa similar do mesmo segmento} estava com o mesmo desafio que muitas empresas de {segmento}: {dor}. Em 3 meses usando nossa solução, conseguiram {resultado com números}. Acha que vale explorar algo assim para a {Empresa}?</p>

<h2>Template 4: Último follow-up</h2>
<p><em>Assunto: Devo parar de enviar e-mails?</em></p>
<p>{Nome}, não quero ser inconveniente. Se {solução} não faz sentido para a {Empresa} agora, sem problemas. Mas se em algum momento quiser explorar como {benefício}, estou à disposição. Posso entrar em contato em outro momento?</p>

<h2>Template 5: Reengajamento</h2>
<p><em>Assunto: Novidades para {segmento}</em></p>
<p>Olá {Nome},<br>Há uns meses conversamos sobre {tema}. Desde então, lançamos {novidade/funcionalidade} que tem ajudado empresas de {segmento} a {resultado novo}. Quer ver como ficou?</p>

<h2>Automatize seus e-mails</h2>
<p>No TurboVenda, a IA gera mensagens personalizadas para cada lead usando os dados da empresa. Você configura a sequência uma vez e o sistema envia automaticamente, com intervalos programados e follow-ups inteligentes. Saiba como usar <a href="/blog/whatsapp-para-vendas-b2b">WhatsApp para vendas B2B</a> como canal complementar.</p>
"""
    },
    {
        'slug': 'prospecao-outbound-guia',
        'titulo': 'Prospecção Outbound: Guia Completo para Vendas B2B',
        'desc': 'Aprenda o que é prospecção outbound, como montar um processo do zero e quais ferramentas usar para vender mais no B2B.',
        'keywords': 'prospecção outbound, outbound marketing, vendas B2B, prospecção ativa, cold outreach',
        'data': '2026-06-10',
        'tempo': '10 min',
        'conteudo': """
<p>Prospecção outbound é quando <strong>você vai atrás do cliente</strong>, em vez de esperar ele chegar. No B2B, onde o ticket médio é alto e o ciclo de venda é longo, outbound bem feito é a forma mais rápida de gerar pipeline.</p>

<h2>Outbound vs Inbound: qual escolher?</h2>
<p>Inbound (blog, SEO, conteúdo) traz leads no médio/longo prazo. Outbound traz leads <strong>agora</strong>. O ideal é combinar os dois, mas se você precisa de resultado rápido, comece pelo outbound.</p>
<ul>
<li><strong>Inbound</strong>: volume maior, custo menor por lead, ciclo mais longo</li>
<li><strong>Outbound</strong>: volume menor, custo maior, mas leads mais qualificados e ciclo mais curto</li>
</ul>

<h2>5 etapas de um processo outbound eficiente</h2>

<h3>1. Defina seu ICP (Perfil de Cliente Ideal)</h3>
<p>Antes de prospectar, saiba exatamente quem você busca: segmento, porte, região, cargo do decisor. Quanto mais específico, melhor a taxa de conversão.</p>

<h3>2. Monte sua lista de empresas</h3>
<p>Use fontes como Google, LinkedIn, associações comerciais e <a href="/blog/como-gerar-leads-qualificados">ferramentas de geração de leads</a>. O TurboVenda automatiza essa etapa usando IA para varrer a internet e encontrar empresas que compram o que você vende.</p>

<h3>3. Enriqueça os dados</h3>
<p>Nome da empresa não basta. Você precisa de: telefone, e-mail, CNPJ, nome do decisor, cargo. Ferramentas de enriquecimento cruzam dados da Receita Federal e sites corporativos.</p>

<h3>4. Crie sequências de contato</h3>
<p>Um único e-mail ou ligação raramente converte. Monte uma sequência multi-canal: e-mail → ligação → WhatsApp → follow-up. Veja <a href="/blog/email-marketing-b2b-templates">templates de e-mail B2B prontos</a>.</p>

<h3>5. Meça e otimize</h3>
<p>Acompanhe: taxa de resposta, taxa de agendamento, conversão por canal. Um <a href="/blog/crm-para-pequenas-empresas">CRM organizado</a> é essencial para não perder o controle.</p>

<h2>Ferramentas para prospecção outbound</h2>
<p>O TurboVenda combina as etapas 2, 3 e 4 numa única plataforma: a IA busca empresas, extrai contatos completos e alimenta seu pipeline. Você foca no que importa: <strong>fechar negócio</strong>.</p>
"""
    },
    {
        'slug': 'como-encontrar-clientes-pela-internet',
        'titulo': 'Como Encontrar Clientes pela Internet: 6 Formas Práticas',
        'desc': 'Descubra 6 formas práticas de encontrar novos clientes pela internet para sua empresa B2B. Do Google ao LinkedIn, com ferramentas gratuitas.',
        'keywords': 'como encontrar clientes, encontrar clientes pela internet, captar clientes online, achar clientes B2B',
        'data': '2026-06-15',
        'tempo': '8 min',
        'conteudo': """
<p>Encontrar clientes pela internet não é sorte — é método. Existem dezenas de fontes públicas com dados de empresas que você pode usar para montar uma lista de prospecção. Veja as 6 formas mais eficientes.</p>

<h2>1. Busca avançada no Google</h2>
<p>Use operadores de busca para filtrar resultados: <code>"distribuidora" + "contato" + "SP"</code> retorna páginas de contato de distribuidoras em São Paulo. Combine com <code>site:linkedin.com</code> para encontrar decisores.</p>

<h2>2. LinkedIn (gratuito)</h2>
<p>O LinkedIn é a maior base de profissionais do mundo. Use o filtro de busca por cargo, empresa, setor e região. Conecte com decisores e envie mensagens personalizadas.</p>

<h2>3. Google Maps</h2>
<p>Para negócios locais, o Google Maps é uma mina de ouro. Busque "fábrica de [produto] em [cidade]" e você terá nome, telefone, site e avaliações.</p>

<h2>4. Receita Federal (CNPJ)</h2>
<p>Sites como a consulta pública da Receita Federal permitem buscar empresas por CNAE (atividade econômica), estado e situação cadastral. Ideal para listas segmentadas.</p>

<h2>5. Associações e diretórios setoriais</h2>
<p>Cada setor tem associações com listas de membros. ABRAS (supermercados), ABIOVE (óleos vegetais), ABRASCE (shopping centers) — todas publicam diretórios com contatos.</p>

<h2>6. Ferramentas de prospecção automática</h2>
<p>Fazer tudo manual funciona, mas escala mal. O <a href="/blog/prospecao-outbound-guia">processo outbound completo</a> exige volume. Ferramentas como o TurboVenda automatizam a busca, extração de contatos e alimentação do CRM. Você descreve seu cliente ideal e a IA faz o resto.</p>

<h2>Como escolher a melhor forma?</h2>
<p>Depende do seu ICP e volume. Se você precisa de 10 clientes por mês, busca manual no Google e LinkedIn funciona. Se precisa de 100+, <a href="/blog/automacao-comercial-guia-completo">automação comercial</a> é o caminho.</p>
"""
    },
    {
        'slug': 'pipeline-de-vendas-como-montar',
        'titulo': 'Pipeline de Vendas: Como Montar e Gerenciar seu Funil B2B',
        'desc': 'Aprenda a montar um pipeline de vendas B2B eficiente com etapas claras, métricas certas e ferramentas para não perder nenhuma oportunidade.',
        'keywords': 'pipeline de vendas, funil de vendas B2B, etapas do funil, gestão de pipeline, funil comercial',
        'data': '2026-06-18',
        'tempo': '9 min',
        'conteudo': """
<p>Pipeline de vendas é a representação visual de onde cada oportunidade está no seu processo comercial. Sem pipeline, você não sabe quantos negócios estão em andamento, quais estão parados e onde está perdendo dinheiro.</p>

<h2>Por que pipeline importa?</h2>
<ul>
<li><strong>Previsibilidade</strong>: saber quanto vai faturar no mês que vem</li>
<li><strong>Priorização</strong>: focar nas oportunidades com maior chance de fechar</li>
<li><strong>Diagnóstico</strong>: identificar onde os leads travam e por quê</li>
</ul>

<h2>6 etapas de um pipeline B2B</h2>

<h3>1. Novo (lead bruto)</h3>
<p>Lead acabou de entrar — por prospecção, inbound ou indicação. Ainda não foi contactado.</p>

<h3>2. Contactado</h3>
<p>Você fez o primeiro contato (e-mail, ligação, WhatsApp). Aguardando resposta.</p>

<h3>3. Respondeu</h3>
<p>O lead respondeu. Pode ser positivo ("me conte mais") ou neutro ("agora não"). Registre a resposta.</p>

<h3>4. Qualificado</h3>
<p>O lead tem fit (perfil certo), necessidade e orçamento. Vale investir tempo.</p>

<h3>5. Demo/Proposta</h3>
<p>Apresentou a solução ou enviou proposta comercial. Fase de negociação.</p>

<h3>6. Convertido (ganho) ou Perdido</h3>
<p>Registre o motivo em ambos os casos. Leads perdidos são fonte de aprendizado.</p>

<h2>Métricas do pipeline</h2>
<ul>
<li><strong>Taxa de conversão por etapa</strong>: onde os leads travam?</li>
<li><strong>Tempo médio em cada etapa</strong>: negócios parados há muito tempo morrem</li>
<li><strong>Valor total do pipeline</strong>: quanto potencial tem na mesa</li>
<li><strong>Velocidade do pipeline</strong>: quantos dias do primeiro contato ao fechamento</li>
</ul>

<h2>Ferramenta certa para seu pipeline</h2>
<p>Planilha funciona até 20 leads. Acima disso, um <a href="/blog/crm-para-pequenas-empresas">CRM com Kanban</a> é essencial. O TurboVenda oferece pipeline visual com drag-and-drop, timeline de atividades por lead e <a href="/blog/como-gerar-leads-qualificados">geração automática de leads</a> para manter o topo do funil cheio.</p>
"""
    },
    {
        'slug': 'whatsapp-para-vendas-b2b',
        'titulo': 'WhatsApp para Vendas B2B: Como Usar sem Parecer Spam',
        'desc': 'Aprenda a usar o WhatsApp Business para vendas B2B de forma profissional. Dicas, templates e erros para evitar na abordagem comercial.',
        'keywords': 'WhatsApp vendas B2B, WhatsApp Business vendas, mensagem comercial WhatsApp, abordagem WhatsApp',
        'data': '2026-06-20',
        'tempo': '7 min',
        'conteudo': """
<p>O WhatsApp é o canal de comunicação mais usado no Brasil — 99% dos smartphones têm o app. No B2B, ele pode ser uma arma poderosa de vendas <strong>se usado corretamente</strong>. Mal usado, é spam e queima sua marca.</p>

<h2>WhatsApp pessoal vs Business vs API</h2>
<ul>
<li><strong>Pessoal</strong>: serve para conversas individuais, mas não escala</li>
<li><strong>Business</strong>: perfil comercial, catálogo, respostas rápidas, etiquetas — gratuito</li>
<li><strong>API</strong>: automação em escala, integração com CRM, mensagens em massa programadas</li>
</ul>

<h2>5 regras para não parecer spam</h2>

<h3>1. Personalize SEMPRE</h3>
<p>Nunca envie a mesma mensagem para todos. Use o nome da empresa, do decisor e mencione algo específico: "Vi que a {Empresa} atua com {segmento} em {cidade}..."</p>

<h3>2. Primeira mensagem = valor, não venda</h3>
<p>Não comece vendendo. Ofereça algo útil: um dado do setor, uma comparação, um case relevante. A venda vem depois.</p>

<h3>3. Horário comercial</h3>
<p>Respeite o horário. Mensagens às 22h de sábado queimam sua marca. Segunda a sexta, 9h-18h.</p>

<h3>4. Dê saída fácil</h3>
<p>"Se não fizer sentido, sem problemas." Essa frase reduz a resistência e aumenta respostas.</p>

<h3>5. Sequência curta</h3>
<p>Máximo 3 mensagens. Se não respondeu em 3 tentativas, pare. Insistir é spam.</p>

<h2>Template de primeira mensagem</h2>
<p><em>Olá {Nome}, tudo bem? Sou {SeuNome} da {SuaEmpresa}. Vi que a {Empresa} atua com {segmento} — temos ajudado empresas do setor a {benefício}. Posso te mostrar em 5 min como funciona?</em></p>

<h2>Automatizando WhatsApp B2B</h2>
<p>O TurboVenda integra WhatsApp Business para envio em massa com personalização por lead. Cada mensagem usa os dados extraídos automaticamente (nome, empresa, cargo) para parecer uma conversa 1:1, não um disparo genérico. Combine com <a href="/blog/email-marketing-b2b-templates">e-mail marketing B2B</a> para uma <a href="/blog/prospecao-outbound-guia">estratégia outbound multi-canal</a>.</p>
"""
    },
    {
        'slug': 'o-que-e-crm-para-que-serve',
        'titulo': 'O que é CRM e Para que Serve? Guia Simples para PMEs',
        'desc': 'Entenda o que é CRM, para que serve e por que sua empresa precisa de um. Guia simples e direto para pequenas e médias empresas.',
        'keywords': 'o que é CRM, CRM para que serve, CRM significado, sistema CRM, CRM para empresas',
        'data': '2026-06-22',
        'tempo': '6 min',
        'conteudo': """
<p>CRM significa <strong>Customer Relationship Management</strong> — Gestão de Relacionamento com o Cliente. Na prática, é um sistema que organiza todas as informações dos seus clientes e oportunidades de venda num lugar só.</p>

<h2>O que um CRM faz?</h2>
<ul>
<li><strong>Centraliza contatos</strong>: nome, telefone, e-mail, empresa, cargo — tudo num lugar</li>
<li><strong>Organiza o funil</strong>: saber em que etapa cada negociação está</li>
<li><strong>Registra interações</strong>: ligações, e-mails, reuniões, notas</li>
<li><strong>Lembra de follow-ups</strong>: tarefas e lembretes para não esquecer nenhum lead</li>
<li><strong>Mostra métricas</strong>: quantos leads, taxa de conversão, receita prevista</li>
</ul>

<h2>Quem precisa de CRM?</h2>
<p>Se você tem mais de 10 clientes ou oportunidades simultâneas, precisa. Planilha funciona até certo ponto, mas:</p>
<ul>
<li>Não avisa quando um follow-up está atrasado</li>
<li>Não mostra o funil visualmente</li>
<li>Não registra histórico de interações</li>
<li>Não escala quando a equipe cresce</li>
</ul>

<h2>CRM para PMEs: o que procurar?</h2>
<ul>
<li><strong>Simples de usar</strong>: se exige treinamento de 2 semanas, é complicado demais</li>
<li><strong>Pipeline visual</strong>: Kanban com drag-and-drop é o mais intuitivo</li>
<li><strong>Preço acessível</strong>: CRMs enterprise custam R$200+/usuário. PMEs precisam de opções a partir de R$0</li>
<li><strong>Prospecção integrada</strong>: o CRM ideal não só organiza leads, mas <a href="/blog/como-encontrar-clientes-pela-internet">ajuda a encontrar novos</a></li>
</ul>

<h2>CRM + prospecção automática</h2>
<p>A maioria dos CRMs do mercado só organiza leads que você já tem. O TurboVenda vai além: ele <a href="/blog/como-prospectar-clientes-b2b">prospecta automaticamente</a> usando IA, extrai contatos completos e alimenta seu <a href="/blog/pipeline-de-vendas-como-montar">pipeline</a> sem esforço. É CRM e prospecção numa única ferramenta, a partir de R$0/mês.</p>
"""
    },
    {
        'slug': 'como-prospectar-clinicas-e-consultorios',
        'titulo': 'Como Prospectar Clínicas e Consultórios: Guia para Vendas no Setor de Saúde',
        'desc': 'Aprenda a encontrar clínicas médicas, odontológicas e laboratórios para prospectar. Estratégias específicas para vender no setor de saúde.',
        'keywords': 'prospectar clínicas, vender para consultórios, leads saúde, prospecção médica, vendas saúde',
        'data': '2026-07-25',
        'tempo': '7 min',
        'conteudo': """
<p>O setor de saúde no Brasil tem mais de 350 mil estabelecimentos ativos. Para quem vende equipamentos médicos, software para clínicas, insumos hospitalares ou serviços B2B para saúde, prospectar esse mercado exige abordagem específica.</p>

<h2>Por que prospectar clínicas é diferente</h2>
<p>Diferente de outros segmentos B2B, o setor de saúde tem particularidades:</p>
<ul>
<li><strong>Decisor nem sempre é o médico</strong> — em clínicas de médio porte, quem compra é o administrador ou gerente de compras</li>
<li><strong>Ciclo de venda consultivo</strong> — equipamentos médicos exigem demonstração e aprovação técnica</li>
<li><strong>Regulação pesada</strong> — ANVISA, conselhos regionais e normas sanitárias influenciam decisões</li>
<li><strong>Horário restrito</strong> — profissionais de saúde atendem pacientes durante o dia, o melhor horário de contato é entre 12h-14h ou após 18h</li>
</ul>

<h2>Onde encontrar clínicas para prospectar</h2>
<h3>1. Dados abertos da Receita Federal</h3>
<p>Toda clínica tem CNPJ. Os dados abertos do CNPJ permitem filtrar por CNAE (atividade econômica), cidade e data de abertura. O TurboVenda usa esses dados para montar listas segmentadas — veja <a href="/empresas">empresas por segmento e cidade</a> com dados reais.</p>

<h3>2. Conselhos regionais (CRM, CRO)</h3>
<p>Os conselhos de medicina e odontologia publicam cadastros de profissionais. Cruzar com dados de CNPJ revela quais médicos também são sócios de clínicas — ou seja, decisores.</p>

<h3>3. Google Maps e diretórios de saúde</h3>
<p>Plataformas como Doctoralia, BoaConsulta e o próprio Google Maps listam milhares de clínicas com telefone, endereço e especialidade. O TurboVenda automatiza essa coleta.</p>

<h2>Modelo de abordagem para clínicas</h2>
<p>E-mails para clínicas que funcionam seguem uma fórmula: <strong>menção ao segmento + dor específica + prova rápida</strong>.</p>
<p>Exemplo: <em>"Olá [Nome], vi que a [Clínica] atua com ortopedia em [Cidade]. Ajudo fornecedores do setor de saúde a encontrar clínicas novas — semana passada entregamos 47 contatos de clínicas recém-abertas no Paraná. Posso mostrar em 5 min?"</em></p>

<h2>Automatizando a prospecção no setor de saúde</h2>
<p>Com o TurboVenda, você descreve seu público (ex: "clínicas odontológicas com mais de 3 dentistas no Sul do Brasil") e a IA monta a lista com razão social, CNPJ, bairro e porte. Depois, o CRM organiza a abordagem por <a href="/blog/email-marketing-b2b-templates">e-mail</a> ou <a href="/blog/whatsapp-para-vendas-b2b">WhatsApp</a>. Conheça mais sobre <a href="/para/saude">prospecção para o setor de saúde</a>.</p>
"""
    },
    {
        'slug': 'crm-para-distribuidora',
        'titulo': 'CRM para Distribuidora: Como Organizar Vendas e Expandir Carteira',
        'desc': 'Saiba como distribuidoras e atacadistas usam CRM para prospectar novos PDVs, organizar rotas e aumentar faturamento.',
        'keywords': 'CRM distribuidora, CRM atacadista, sistema vendas distribuidora, prospectar PDV, expandir carteira',
        'data': '2026-07-23',
        'tempo': '7 min',
        'conteudo': """
<p>Distribuidoras vivem de volume e capilaridade. Quanto mais PDVs (pontos de venda) ativos na carteira, maior o faturamento. Mas gerenciar centenas de clientes, rotas e pedidos sem um CRM é receita para perder vendas.</p>

<h2>O problema de distribuidoras sem CRM</h2>
<ul>
<li><strong>Vendedores usam planilha ou caderno</strong> — quando saem, levam a carteira junto</li>
<li><strong>Sem visibilidade de pipeline</strong> — não sabe quantos PDVs novos estão em negociação</li>
<li><strong>Follow-up esquecido</strong> — prospects esfriam porque ninguém ligou de volta</li>
<li><strong>Territórios sem cobertura</strong> — regiões inteiras sem prospecção ativa</li>
</ul>

<h2>O que muda com um CRM</h2>
<p>Um CRM para distribuidora centraliza toda a operação comercial:</p>
<ul>
<li><strong>Cadastro de PDVs</strong> com endereço, contato do comprador, frequência de pedido</li>
<li><strong>Pipeline visual</strong> — arraste cards entre "Primeiro contato", "Visita agendada", "Proposta enviada", "Cliente ativo"</li>
<li><strong>Histórico de interações</strong> — cada ligação, visita e e-mail registrado</li>
<li><strong>Métricas por vendedor</strong> — quantos PDVs cada um prospecta, visita e converte</li>
</ul>

<h2>Prospectar novos PDVs automaticamente</h2>
<p>O maior diferencial de um CRM com prospecção integrada: encontrar novos pontos de venda sem esforço manual. O TurboVenda busca empresas por segmento e região — por exemplo, "pet shops em Santa Catarina" ou "farmácias no interior de SP" — e entrega nome, CNPJ e contato do responsável. Veja <a href="/empresas">empresas reais por segmento</a> na nossa base.</p>

<p>Combine com <a href="/blog/como-prospectar-clientes-b2b">estratégias de prospecção B2B</a> e um <a href="/blog/pipeline-de-vendas-como-montar">pipeline bem estruturado</a> para escalar sua carteira. Conheça mais sobre <a href="/para/comercio">prospecção para o setor de comércio</a>.</p>
"""
    },
    {
        'slug': 'automacao-comercial-para-industria',
        'titulo': 'Automação Comercial para Indústria: Como Prospectar Compradores Industriais',
        'desc': 'Guia prático de automação comercial para indústrias. Como encontrar compradores, distribuidores e revendas usando IA.',
        'keywords': 'automação comercial indústria, prospectar compradores industriais, vendas indústria, CRM industrial',
        'data': '2026-07-21',
        'tempo': '8 min',
        'conteudo': """
<p>Indústrias dependem de vendas B2B de alto ticket e ciclo longo. O desafio é encontrar compradores qualificados — diretores de produção, gerentes de compras, engenheiros de processo — sem depender exclusivamente de feiras e indicações.</p>

<h2>Os canais tradicionais estão saturados</h2>
<p>Feiras setoriais custam R$20-50 mil por edição. Indicações são valiosas mas não escalam. Ligações frias para PABX têm taxa de contato abaixo de 5%. A automação comercial resolve isso ao combinar <strong>dados públicos + IA + abordagem multi-canal</strong>.</p>

<h2>Como automatizar a prospecção industrial</h2>
<h3>1. Defina seu ICP industrial</h3>
<p>Perfil de Cliente Ideal para indústrias é muito específico: porte (faturamento, número de funcionários), CNAE (atividade econômica), região, e se é fabricante, distribuidor ou integrador.</p>

<h3>2. Monte listas com dados da Receita Federal</h3>
<p>Os dados abertos do CNPJ classificam cada empresa por CNAE, porte e localização. O TurboVenda cruza esses dados para entregar listas segmentadas — por exemplo, <a href="/empresas">metalúrgicas de médio porte no Paraná</a> ou fábricas de embalagens em São Paulo.</p>

<h3>3. Aborde o decisor certo</h3>
<p>Em indústrias, o comprador raramente é quem atende o telefone geral. A prospecção com IA extrai nomes de diretores e gerentes de fontes públicas (LinkedIn, site institucional) e permite abordagem direta via <a href="/blog/email-marketing-b2b-templates">e-mail personalizado</a>.</p>

<h3>4. Mantenha cadência no CRM</h3>
<p>Vendas industriais precisam de 6-12 toques antes do primeiro pedido. Um <a href="/blog/pipeline-de-vendas-como-montar">pipeline</a> bem estruturado garante que nenhum follow-up escape. Saiba mais sobre <a href="/para/industria">prospecção para o setor industrial</a>.</p>
"""
    },
    {
        'slug': 'como-vender-para-cooperativas-agricolas',
        'titulo': 'Como Vender para Cooperativas Agrícolas: Prospecção no Agronegócio',
        'desc': 'Estratégias para prospectar cooperativas agrícolas, cerealistas e empresas do agronegócio. Como encontrar compradores no agro.',
        'keywords': 'vender cooperativas agrícolas, prospecção agronegócio, vendas agro B2B, cooperativas agro',
        'data': '2026-07-19',
        'tempo': '7 min',
        'conteudo': """
<p>O agronegócio brasileiro representa 24% do PIB. Cooperativas agrícolas, cerealistas, distribuidoras de insumos e indústrias de processamento movimentam bilhões em compras B2B. O problema: encontrar o decisor certo nessas organizações exige estratégia.</p>

<h2>Quem compra no agro</h2>
<ul>
<li><strong>Cooperativas</strong> — gerente comercial ou diretor de compras (não o presidente)</li>
<li><strong>Cerealistas</strong> — proprietário ou gerente de operações</li>
<li><strong>Distribuidoras de insumos</strong> — comprador ou gerente de produto</li>
<li><strong>Indústrias de processamento</strong> — gerente industrial ou de suprimentos</li>
</ul>

<h2>Onde encontrar empresas do agro para prospectar</h2>
<p>O TurboVenda cruza dados da Receita Federal filtrando por CNAEs do agronegócio — fabricação de rações, comércio de cereais, máquinas agrícolas — e entrega listas com razão social, cidade, porte e ano de abertura. Explore a <a href="/empresas">base de empresas por segmento</a>.</p>

<h2>Calendário de prospecção no agro</h2>
<p>O agronegócio tem sazonalidade forte:</p>
<ul>
<li><strong>Jan-Mar</strong>: colheita de soja/milho — decisores focados na operação, prospecção mais difícil</li>
<li><strong>Abr-Jun</strong>: entressafra — melhor janela para prospectar equipamentos e serviços</li>
<li><strong>Jul-Set</strong>: planejamento da safra seguinte — decisões de compra de insumos e maquinário</li>
<li><strong>Out-Dez</strong>: plantio — investimentos já definidos, foco em entrega</li>
</ul>

<p>A prospecção contínua com <a href="/blog/automacao-comercial-guia-completo">automação comercial</a> garante presença no momento certo. Conheça as soluções para <a href="/para/agronegocio">prospecção no agronegócio</a>.</p>
"""
    },
    {
        'slug': 'prospectar-empresas-de-tecnologia',
        'titulo': 'Como Prospectar Empresas de Tecnologia: Guia para Vendas B2B em Tech',
        'desc': 'Aprenda a encontrar software houses, startups e consultorias de TI para prospectar. Estratégias de vendas B2B para o setor de tecnologia.',
        'keywords': 'prospectar empresas tecnologia, vendas B2B tech, leads TI, prospecção startups, vender para software house',
        'data': '2026-07-17',
        'tempo': '7 min',
        'conteudo': """
<p>Empresas de tecnologia são um dos melhores mercados B2B para prospectar: decisores conectados, orçamento para ferramentas, e ciclos de decisão mais curtos que indústria tradicional. O desafio é se destacar num mercado que já recebe muita prospecção.</p>

<h2>O perfil do comprador tech</h2>
<p>CTOs, heads de engenharia e founders de startups são bombardeados por e-mails de vendas. Para converter, sua abordagem precisa:</p>
<ul>
<li><strong>Ser técnica</strong> — jargão genérico de vendas não funciona com devs e CTOs</li>
<li><strong>Mostrar valor imediato</strong> — demo ou trial, não slides</li>
<li><strong>Respeitar o canal</strong> — Slack e e-mail são preferidos a ligação fria</li>
</ul>

<h2>Encontrando empresas de tech para prospectar</h2>
<p>Dados da Receita Federal classificam empresas por CNAE. Os CNAEs de tecnologia incluem desenvolvimento de software (6201-5), consultoria em TI (6204-0) e suporte técnico (6209-1). O TurboVenda filtra essas empresas por região e porte — explore a <a href="/empresas">base de empresas de tecnologia</a>.</p>

<h2>Estratégias que funcionam em tech</h2>
<h3>1. Prospecção por sinal de crescimento</h3>
<p>Empresas contratando (vagas abertas) ou que receberam investimento têm orçamento disponível. Combine dados de CNPJ com monitoramento de vagas.</p>

<h3>2. Comunidades e eventos</h3>
<p>Meetups, conferências e comunidades online (Discord, Slack) são onde decisores tech passam tempo. Participar genuinamente gera leads quentes.</p>

<h3>3. Conteúdo técnico</h3>
<p>Blog posts e ferramentas gratuitas atraem tráfego orgânico de devs e CTOs. Combine com <a href="/blog/como-gerar-leads-qualificados">estratégias de geração de leads</a> para converter visitantes em trials.</p>

<p>Conheça mais sobre <a href="/para/tecnologia">prospecção no setor de tecnologia</a>.</p>
"""
    },
    {
        'slug': 'como-prospectar-contabilidades',
        'titulo': 'Como Prospectar Escritórios de Contabilidade: Vendas B2B para Contadores',
        'desc': 'Estratégias para vender para escritórios de contabilidade. Como encontrar contadores e oferecer produtos e serviços B2B.',
        'keywords': 'prospectar contabilidade, vender para contadores, leads contabilidade, vendas B2B contabilidade',
        'data': '2026-07-15',
        'tempo': '6 min',
        'conteudo': """
<p>O Brasil tem mais de 80 mil escritórios de contabilidade ativos. Eles compram software, certificado digital, seguros, materiais de escritório e serviços terceirizados. Se você vende para contadores, a prospecção certa faz toda a diferença.</p>

<h2>Por que contabilidades são bons clientes B2B</h2>
<ul>
<li><strong>Ticket recorrente</strong> — assinaturas de software, certificados digitais renovados anualmente</li>
<li><strong>Decisor acessível</strong> — em escritórios pequenos, o sócio decide; nos maiores, o gerente administrativo</li>
<li><strong>Multiplicador</strong> — um contador satisfeito indica para outros contadores e para seus clientes</li>
</ul>

<h2>Onde encontrar escritórios de contabilidade</h2>
<p>O CNAE 6920-6 (atividades de contabilidade) identifica todos os escritórios registrados na Receita Federal. O TurboVenda filtra por cidade e porte, entregando listas prontas para abordagem. Veja <a href="/empresas">empresas por segmento e região</a>.</p>

<h2>Abordagem que funciona com contadores</h2>
<p>Contadores são pragmáticos e ocupados. A melhor abordagem é direta e focada em economia de tempo ou dinheiro:</p>
<p><em>"[Nome], vi que a [Escritório] atende empresas em [Cidade]. Temos [produto] que economiza X horas/mês no processo de [tarefa]. Posso mostrar em 5 min como funciona?"</em></p>

<p>Combine prospecção de contabilidades com as técnicas de <a href="/blog/email-marketing-b2b-templates">e-mail marketing B2B</a> e <a href="/blog/whatsapp-para-vendas-b2b">WhatsApp para vendas</a>. Conheça mais sobre <a href="/para/servicos">prospecção para o setor de serviços</a>.</p>
"""
    },
    {
        'slug': 'como-prospectar-metalurgicas',
        'titulo': 'Como Prospectar Metalúrgicas e Indústrias de Usinagem',
        'desc': 'Guia prático para encontrar metalúrgicas, tornearias e indústrias de usinagem para prospectar. Vendas B2B no setor metalúrgico.',
        'keywords': 'prospectar metalúrgicas, vendas metalurgia, leads usinagem, prospecção industrial, metalúrgica B2B',
        'data': '2026-07-13',
        'tempo': '6 min',
        'conteudo': """
<p>O setor metalúrgico brasileiro emprega mais de 500 mil trabalhadores em metalúrgicas, tornearias, funções e indústrias de usinagem. São empresas que compram matéria-prima, ferramentas, equipamentos, EPI, gases industriais e serviços de manutenção. Prospectar esse mercado exige conhecer a cadeia.</p>

<h2>Tipos de metalúrgicas e o que compram</h2>
<ul>
<li><strong>Tornearias e usinagem</strong> — ferramentas de corte, fluidos de usinagem, máquinas CNC</li>
<li><strong>Serralheria e caldeiraria</strong> — chapas, tubos, eletrodos, gases de soldagem</li>
<li><strong>Fundições</strong> — matéria-prima (sucata, lingotes), refratários, areia</li>
<li><strong>Tratamento de superfície</strong> — produtos químicos, EPIs, equipamentos de banho</li>
</ul>

<h2>Como encontrar metalúrgicas para prospectar</h2>
<p>Os dados da Receita Federal permitem filtrar por CNAEs como fabricação de estruturas metálicas (2511-0), usinagem (2539-0) e obras de caldeiraria (2513-6). O TurboVenda organiza esses dados por cidade e porte — veja na <a href="/empresas">base de empresas por segmento</a>.</p>

<h2>Melhor abordagem para o setor metalúrgico</h2>
<p>Decisores em metalúrgicas são práticos e técnicos. Evite jargão de marketing; foque em:</p>
<ul>
<li>Economia de custo ou tempo (ex: "reduz troca de ferramenta em 40%")</li>
<li>Prova técnica (fichas técnicas, comparativos de desempenho)</li>
<li>Visita presencial ou vídeo demonstrativo</li>
</ul>

<p>Combine com <a href="/blog/prospecao-outbound-guia">prospecção outbound</a> e <a href="/blog/automacao-comercial-guia-completo">automação comercial</a> para escalar. Conheça mais sobre <a href="/para/industria">prospecção para o setor industrial</a>.</p>
"""
    },
    {
        'slug': 'turbovenda-vs-rdstation',
        'titulo': 'TurboVenda vs RD Station: Qual CRM Escolher para Prospecção B2B?',
        'desc': 'Comparativo entre TurboVenda e RD Station CRM. Preços, funcionalidades e qual é melhor para prospecção outbound B2B.',
        'keywords': 'TurboVenda vs RD Station, alternativa RD Station, comparar CRM, CRM prospecção B2B, RD Station alternativa',
        'data': '2026-07-27',
        'tempo': '6 min',
        'conteudo': """
<p>Se você está escolhendo um CRM para prospecção B2B, provavelmente já viu o RD Station. É a ferramenta mais conhecida no Brasil — mas será que é a melhor opção para <strong>prospecção outbound</strong>?</p>

<h2>Diferenças fundamentais</h2>
<p>O RD Station nasceu como ferramenta de <strong>inbound marketing</strong> (landing pages, formulários, automação de e-mail). O CRM veio depois. O TurboVenda nasceu como ferramenta de <strong>prospecção outbound</strong> com IA — o CRM é parte do fluxo de prospecção, não um produto separado.</p>

<h2>Comparativo de funcionalidades</h2>
<table style="width:100%;border-collapse:collapse;margin:16px 0">
<tr style="border-bottom:2px solid rgba(255,255,255,.1)"><th style="text-align:left;padding:8px">Funcionalidade</th><th style="padding:8px">TurboVenda</th><th style="padding:8px">RD Station CRM</th></tr>
<tr style="border-bottom:1px solid rgba(255,255,255,.05)"><td style="padding:8px">Prospecção automática com IA</td><td style="text-align:center;padding:8px">✅</td><td style="text-align:center;padding:8px">❌</td></tr>
<tr style="border-bottom:1px solid rgba(255,255,255,.05)"><td style="padding:8px">Busca de empresas por CNAE/região</td><td style="text-align:center;padding:8px">✅</td><td style="text-align:center;padding:8px">❌</td></tr>
<tr style="border-bottom:1px solid rgba(255,255,255,.05)"><td style="padding:8px">Extração de contatos (decisores)</td><td style="text-align:center;padding:8px">✅</td><td style="text-align:center;padding:8px">❌</td></tr>
<tr style="border-bottom:1px solid rgba(255,255,255,.05)"><td style="padding:8px">CRM com Kanban</td><td style="text-align:center;padding:8px">✅</td><td style="text-align:center;padding:8px">✅</td></tr>
<tr style="border-bottom:1px solid rgba(255,255,255,.05)"><td style="padding:8px">E-mail em massa</td><td style="text-align:center;padding:8px">✅</td><td style="text-align:center;padding:8px">✅</td></tr>
<tr style="border-bottom:1px solid rgba(255,255,255,.05)"><td style="padding:8px">Landing pages</td><td style="text-align:center;padding:8px">❌</td><td style="text-align:center;padding:8px">✅</td></tr>
<tr style="border-bottom:1px solid rgba(255,255,255,.05)"><td style="padding:8px">Automação de inbound</td><td style="text-align:center;padding:8px">❌</td><td style="text-align:center;padding:8px">✅</td></tr>
<tr><td style="padding:8px">Preço inicial</td><td style="text-align:center;padding:8px">R$ 0/mês</td><td style="text-align:center;padding:8px">R$ 0/mês</td></tr>
</table>

<h2>Quando escolher o TurboVenda</h2>
<ul>
<li>Seu modelo de vendas é <strong>outbound</strong> — você vai atrás do cliente</li>
<li>Precisa de <strong>listas de empresas</strong> segmentadas por região e setor</li>
<li>Quer <strong>prospecção automática</strong> rodando 24/7 sem SDR</li>
<li>Equipe pequena que precisa de <a href="/blog/o-que-e-crm-para-que-serve">CRM simples</a> + prospecção num lugar só</li>
</ul>

<h2>Quando escolher o RD Station</h2>
<ul>
<li>Seu modelo é <strong>inbound</strong> — gera leads via conteúdo e formulários</li>
<li>Precisa de <strong>landing pages</strong> e automação de marketing</li>
<li>Já tem base de leads e quer nurturing por e-mail</li>
</ul>

<p>Para prospecção outbound B2B, o TurboVenda entrega o que o RD Station não faz: encontrar empresas novas. <a href="/cadastro">Teste grátis com 50 leads</a>.</p>
"""
    },
]

# Guias de problema/solução (out/2026) — cada um responde a uma busca do
# ICP listada em docs/trafego/contexto.md e aponta para uma ferramenta grátis
from conteudo_guias import GUIAS  # noqa: E402
BLOG_POSTS += GUIAS

# Título da aba/resultado de busca (≤ 60) para os posts cujo título passa
# disso; o H1 e o og:title continuam com o título completo
TITULOS_SEO_BLOG = {
    'base-de-dados-de-empresas-cnpj': 'Base de Dados de Empresas CNPJ: O Que É e Como Usar',
    'automacao-comercial-para-industria': 'Automação Comercial para Indústria: Como Prospectar',
    'como-prospectar-clinicas-e-consultorios': 'Como Prospectar Clínicas e Consultórios',
    'como-prospectar-contabilidades': 'Como Prospectar Escritórios de Contabilidade',
    'mailing-de-empresas': 'Mailing de Empresas Grátis: Onde Conseguir e Riscos',
    'como-encontrar-o-decisor-da-empresa': 'Como Encontrar o Decisor da Empresa pelo CNPJ',
    'como-vender-para-industrias': 'Como Vender para Indústrias: Quem Decide e Como Abordar',
    'prospectar-empresas-de-tecnologia': 'Como Prospectar Empresas de Tecnologia',
    'quantos-leads-preciso-para-bater-a-meta': 'Quantos Leads Preciso para Bater a Meta? Funil Reverso',
    'como-vender-para-cooperativas-agricolas': 'Como Vender para Cooperativas Agrícolas',
    'crm-para-distribuidora': 'CRM para Distribuidora: Organize Vendas e Carteira',
    'follow-up-de-vendas': 'Follow-up de Vendas: Quantas Vezes Insistir',
    'turbovenda-vs-rdstation': 'TurboVenda vs RD Station: Qual Escolher para Prospecção',
    'mensagem-de-prospeccao-whatsapp': 'Mensagem de Prospecção no WhatsApp: 12 Modelos Prontos',
    'como-montar-lista-de-prospeccao': 'Como Montar uma Lista de Prospecção B2B',
}
for _post in BLOG_POSTS:
    _post.setdefault('titulo_seo', TITULOS_SEO_BLOG.get(_post['slug']) or _post['titulo'])

# Resposta direta (40–60 palavras) logo abaixo do H1: é o trecho que buscador
# e assistente de IA citam. Cada uma resume o próprio post, sem dado novo.
RESPOSTAS_DIRETAS = {
    'como-prospectar-clientes-b2b': (
        'Prospectar clientes B2B é identificar empresas que se encaixam no seu perfil de '
        'cliente ideal e abordá-las de forma ativa. As cinco estratégias que mais funcionam '
        'são outbound com IA, e-mail personalizado, LinkedIn, indicações e parcerias, e '
        'conteúdo. O resultado depende de lista certa, mensagem personalizada e acompanhamento '
        'das métricas de cada etapa.'),
    'automacao-comercial-guia-completo': (
        'Automação comercial é usar tecnologia para fazer tarefas de vendas sem trabalho '
        'manual: buscar leads por segmento e cidade, enviar o primeiro contato por e-mail ou '
        'WhatsApp, fazer o follow-up e organizar o pipeline. A equipe gasta menos tempo com '
        'tarefa repetitiva e mais tempo negociando. Dá para começar pela prospecção e pelo '
        'follow-up.'),
    'base-de-dados-de-empresas-cnpj': (
        'A Receita Federal publica o cadastro dos CNPJs como dado aberto: qualquer pessoa pode '
        'baixar sem custo. A base traz razão social, atividade (CNAE), endereço, situação, data '
        'de abertura e sócios, mas nem sempre telefone e e-mail atualizados. Para prospectar, '
        'filtre por CNAE e cidade, use a data de abertura como gatilho e os sócios para chegar '
        'ao decisor.'),
    'mensagem-de-prospeccao-whatsapp': (
        'Uma boa mensagem de prospecção no WhatsApp B2B é curta, diz logo quem você é e por que '
        'está escrevendo, traz algo real sobre a empresa (cidade, segmento ou produto) e termina '
        'com uma única pergunta. Evite áudio no primeiro contato e textos longos. Abaixo há 12 '
        'modelos prontos para contato frio, indicação, empresa recém-aberta e retomada.'),
    'quantos-leads-preciso-para-bater-a-meta': (
        'Use o funil reverso: comece pela meta de faturamento, descubra quantas vendas ela exige '
        'e volte etapa por etapa usando as suas taxas de conversão, de proposta até lead. O '
        'resultado mostra quantas empresas abordar por mês e por dia. Considere também o ciclo '
        'de venda, porque o lead de hoje fecha no mês seguinte.'),
    'como-encontrar-o-decisor-da-empresa': (
        'Em empresa pequena, quem decide a compra costuma ser o dono ou um dos sócios; na média, '
        'um gestor de área avalia e a diretoria aprova. Para achar o nome, comece pelo quadro de '
        'sócios (QSA) publicado pela Receita, confira no site da empresa e no LinkedIn e confirme '
        'com quem atende antes de mandar a proposta.'),
}
for _post in BLOG_POSTS:
    _post.setdefault('resposta', RESPOSTAS_DIRETAS.get(_post['slug']))

import links_internos  # noqa: E402
# Pilar + satélites por cluster e similaridade de texto (antes cada post
# listava os outros 29 como "relacionados")
_LINKS_BLOG = links_internos.montar(BLOG_POSTS)


@app.route('/')
def landing():
    return render_template('landing.html', ga_id=GA_MEASUREMENT_ID)


@app.route('/blog')
def blog_index():
    ld_blog = json.dumps({
        '@context': 'https://schema.org', '@type': 'Blog',
        'name': 'Blog do TurboVenda', 'url': f'{_SITE}/blog', 'inLanguage': 'pt-BR',
        'publisher': {'@id': f'{_SITE}/#organizacao'},
        'blogPost': [{'@type': 'BlogPosting', 'headline': p['titulo'],
                      'url': f"{_SITE}/blog/{p['slug']}", 'datePublished': p['data']}
                     for p in BLOG_POSTS],
    }, ensure_ascii=False)
    ld_trilha = json.dumps({
        '@context': 'https://schema.org', '@type': 'BreadcrumbList',
        'itemListElement': [
            {'@type': 'ListItem', 'position': 1, 'name': 'Início', 'item': f'{_SITE}/'},
            {'@type': 'ListItem', 'position': 2, 'name': 'Blog', 'item': f'{_SITE}/blog'}],
    }, ensure_ascii=False)
    return render_template('blog.html',
                           posts=BLOG_POSTS, ld_json=[ld_blog, ld_trilha],
                           mais_posts=_crescimento_blog() if _crescimento_blog else [],
                           ga_id=GA_MEASUREMENT_ID)


@app.route('/blog/<slug>')
def blog_post(slug):
    post = next((p for p in BLOG_POSTS if p['slug'] == slug), None)
    if not post:
        # perguntas e guias gerados no banco (conteudo_paginas) moram no /blog também
        pagina = _render_pagina_conteudo(f'/blog/{slug}') if _render_pagina_conteudo else None
        return pagina if pagina is not None else (render_template('404.html'), 404)
    return render_template('blog_post.html',
                           post=post,
                           posts=BLOG_POSTS,
                           links=_LINKS_BLOG.get(slug),
                           segmentos=SEGMENTOS,
                           ga_id=GA_MEASUREMENT_ID)


@app.route('/robots.txt')
def robots_txt():
    # Um grupo só: crawler citado em grupo próprio ignora o "*", e os grupos
    # antigos (só "Allow: /") liberavam a área logada para GPTBot e ClaudeBot.
    # Os de busca e citação vão nomeados para a liberação ficar explícita;
    # os só de treino (CCBot, Bytespider...) seguem pelo "*" até decisão.
    agentes = ('*', 'Googlebot', 'Bingbot', 'Applebot', 'DuckDuckBot',
               'OAI-SearchBot', 'ChatGPT-User', 'GPTBot',
               'PerplexityBot', 'Perplexity-User',
               'ClaudeBot', 'Claude-SearchBot', 'Claude-User',
               'Google-Extended')
    bloqueados = ('/api/', '/admin/', '/dashboard', '/configurar', '/logout',
                  '/trial-expirado', '/assinar', '/pagamento/', '/t/')
    txt = (''.join(f'User-agent: {a}\n' for a in agentes)
           + 'Allow: /\n'
           + ''.join(f'Disallow: {b}\n' for b in bloqueados)
           + '\nSitemap: https://www.turbovenda.com.br/sitemap.xml\n')
    return app.response_class(txt, mimetype='text/plain')


SEGMENTOS = [
    {
        'slug': 'agronegocio', 'nome': 'Agronegócio',
        'desc': 'Encontre cooperativas, distribuidores de insumos, revendas agrícolas e agroindústrias automaticamente. O TurboVenda prospecta compradores do agro em todo o Brasil.',
        'exemplos': 'cooperativas, revendas de insumos, distribuidores de defensivos, agroindústrias, cerealistas, frigoríficos, fazendas produtoras',
        'dores': [
            'Encontrar decisores de compra (gerentes de compras, diretores de cooperativas) sem depender de indicação ou feira agrícola',
            'Prospectar revendas e distribuidoras em regiões remotas onde visitas presenciais são caras e demoradas',
            'Manter um pipeline constante de leads qualificados entre safras, quando o fluxo comercial diminui',
            'Identificar agroindústrias que estão expandindo capacidade ou abrindo novas unidades',
        ],
        'msg_exemplo': 'Olá [Nome], vi que a [Empresa] atua com distribuição de insumos na região de [Cidade]. Trabalho com uma solução que ajuda fornecedores do agro a encontrar novas revendas e cooperativas para vender — o sistema monta a lista com o contato de quem compra. Posso mostrar como funciona em 5 minutos?',
        'faq': [
            ('Funciona para empresas que vendem para o agro?', 'Sim. O TurboVenda encontra cooperativas, revendas, distribuidores e agroindústrias a partir de buscas inteligentes com IA. Você define o perfil (ex: "distribuidores de fertilizantes no Mato Grosso") e o robô prospecta 24/7.'),
            ('Quais dados o TurboVenda extrai de empresas do agronegócio?', 'Telefone, email, CNPJ, razão social, endereço, site e nome de decisores (quando disponível publicamente). Dados de fontes públicas como Google, LinkedIn e sites institucionais.'),
            ('Consigo filtrar por região ou tipo de cultura?', 'Sim. Você pode definir termos como "cooperativas de soja no Paraná" ou "revendas de sementes em Goiás". A IA gera variações e o robô varre resultados regionalizados.'),
        ],
    },
    {
        'slug': 'industria', 'nome': 'Indústria',
        'desc': 'Prospecte fábricas, metalúrgicas, indústrias alimentícias e manufaturas. Encontre compradores industriais com telefone, email e decisores.',
        'exemplos': 'metalúrgicas, fábricas, indústrias alimentícias, indústrias químicas, manufaturas, siderúrgicas, embalagens',
        'dores': [
            'Mapear compradores industriais (diretores de produção, engenheiros de processo) sem acesso a bases de dados caras como Econodata',
            'Prospectar fábricas de médio porte que não aparecem em feiras ou não têm site atualizado',
            'Encontrar novas indústrias em parques industriais ou distritos que estão expandindo operações',
            'Manter cadência de prospecção outbound mesmo com equipe comercial reduzida',
        ],
        'msg_exemplo': 'Olá [Nome], vi que a [Empresa] é uma metalúrgica em [Cidade] e trabalha com usinagem de peças. Ajudo fornecedores industriais a encontrar novos compradores automaticamente — o sistema gera listas de fábricas com contato direto do decisor. Podemos conversar 5 minutos sobre como funciona?',
        'faq': [
            ('O TurboVenda encontra indústrias de qualquer segmento?', 'Sim. Metalúrgicas, alimentícias, químicas, plásticos, embalagens, usinagem, eletrônica — você define o perfil industrial desejado e a IA adapta a busca.'),
            ('Consigo prospectar por porte ou localização da indústria?', 'Sim. Defina termos como "indústrias alimentícias médio porte em São Paulo" ou "fábricas de embalagens no Sul". O robô filtra e entrega contatos regionalizados.'),
            ('Os dados incluem nome do comprador/decisor?', 'Quando disponível publicamente (LinkedIn, site institucional), sim. O TurboVenda extrai nomes de diretores, gerentes de compras e engenheiros listados em fontes públicas.'),
        ],
    },
    {
        'slug': 'tecnologia', 'nome': 'Tecnologia',
        'desc': 'Encontre software houses, consultorias de TI, startups e empresas de tecnologia. Prospecte decisores de tech com IA.',
        'exemplos': 'software houses, consultorias de TI, startups SaaS, integradores de sistemas, empresas de cloud, fintechs',
        'dores': [
            'Encontrar CTOs e heads de engenharia de empresas que estão contratando ou escalando time (sinal de orçamento disponível)',
            'Prospectar startups em estágio seed/série A que precisam de ferramentas mas não aparecem em diretórios tradicionais',
            'Mapear integradores e consultorias de TI que revendem soluções ou fazem parcerias tecnológicas',
            'Manter pipeline ativo num mercado onde decisores trocam de empresa frequentemente',
        ],
        'msg_exemplo': 'Olá [Nome], vi que a [Empresa] é uma software house em [Cidade] focada em [nicho]. Trabalho com uma ferramenta que encontra empresas de tecnologia que estão expandindo — entrega nome, email e telefone do decisor. Quer ver como funciona?',
        'faq': [
            ('Funciona para vender SaaS B2B?', 'Sim. Defina o perfil (ex: "empresas de e-commerce com mais de 50 funcionários") e o TurboVenda entrega contatos com email e telefone do decisor. Ideal para SDRs de SaaS.'),
            ('Consigo encontrar startups que acabaram de receber investimento?', 'O TurboVenda busca em fontes públicas. Se a startup tem site, LinkedIn ou aparece em diretórios, ela será encontrada. Combinando termos como "startup série A fintech" você refina bastante.'),
            ('Integra com meu CRM atual?', 'Você pode exportar em CSV para importar em qualquer CRM. O plano Pro tem API REST para integração direta com HubSpot, Pipedrive e outros via webhook.'),
        ],
    },
    {
        'slug': 'saude', 'nome': 'Saúde',
        'desc': 'Prospecte clínicas, hospitais, laboratórios e distribuidores de equipamentos médicos. Encontre compradores do setor de saúde.',
        'exemplos': 'clínicas, hospitais, laboratórios, distribuidores de equipamentos médicos, farmácias de manipulação, planos de saúde',
        'dores': [
            'Encontrar administradores e diretores de clínicas que tomam decisão de compra (não apenas o médico)',
            'Prospectar laboratórios e clínicas que estão abrindo ou expandindo unidades em novas cidades',
            'Mapear distribuidores de material hospitalar em regiões fora dos grandes centros',
            'Manter pipeline de vendas consultivas com ciclo longo sem perder follow-up',
        ],
        'msg_exemplo': 'Olá [Nome], vi que a [Empresa] atua como distribuidora de equipamentos médicos em [Estado]. Ajudo empresas do setor de saúde a encontrar novas clínicas e laboratórios para prospectar — o sistema entrega lista com telefone e email do responsável. Posso mostrar um exemplo real em 5 minutos?',
        'faq': [
            ('O TurboVenda encontra clínicas e consultórios?', 'Sim. Clínicas médicas, odontológicas, laboratórios, hospitais, farmácias de manipulação — qualquer estabelecimento de saúde com presença online é prospectado.'),
            ('Os dados respeitam sigilo médico/LGPD?', 'Sim. O TurboVenda prospecta apenas dados empresariais públicos (CNPJ, telefone comercial, email institucional). Não coleta dados de pacientes ou informações clínicas.'),
            ('Funciona para vender equipamentos médicos ou insumos hospitalares?', 'Perfeitamente. Defina termos como "clínicas de imagem em Minas Gerais" ou "laboratórios de análises clínicas" e receba contatos dos decisores de compra.'),
        ],
    },
    {
        'slug': 'servicos', 'nome': 'Serviços',
        'desc': 'Encontre empresas de contabilidade, advocacia, engenharia, arquitetura e consultorias. Prospecte prestadores de serviço B2B.',
        'exemplos': 'contabilidades, escritórios de advocacia, consultorias, empresas de engenharia, seguradoras, empresas de RH',
        'dores': [
            'Encontrar empresas que precisam dos seus serviços mas não estão buscando ativamente (demanda latente)',
            'Prospectar escritórios e consultorias de médio porte que pagam ticket alto mas são difíceis de localizar',
            'Mapear empresas novas que acabaram de abrir CNPJ e precisam de contabilidade, advocacia ou seguros',
            'Escalar prospecção outbound sem contratar SDR (custo alto para empresas de serviço)',
        ],
        'msg_exemplo': 'Olá [Nome], vi que a [Empresa] é um escritório de contabilidade em [Cidade]. Ajudo prestadores de serviço B2B a encontrar novas empresas para prospectar — o sistema entrega lista de CNPJs recém-abertos ou empresas em crescimento, com telefone e email do sócio. Quer ver como funciona?',
        'faq': [
            ('Funciona para escritórios de contabilidade ou advocacia prospectarem clientes?', 'Sim. Defina o perfil (ex: "empresas de comércio abertas nos últimos 6 meses em Curitiba") e receba leads prontos para abordar. Ideal para serviços que atendem PMEs.'),
            ('Consigo encontrar empresas que acabaram de abrir?', 'O TurboVenda busca em fontes públicas incluindo dados de CNPJ. Combinando termos como "empresa nova" + região + segmento, você encontra negócios recém-criados.'),
            ('Serve para consultorias B2B que vendem projetos?', 'Sim. Consultorias de RH, engenharia, gestão, TI — defina o ICP (tamanho, setor, região) e o robô entrega contatos do decisor para abordagem outbound.'),
        ],
    },
    {
        'slug': 'comercio', 'nome': 'Comércio',
        'desc': 'Prospecte distribuidoras, atacadistas, varejistas e redes de lojas. Encontre compradores comerciais em qualquer região.',
        'exemplos': 'distribuidoras, atacadistas, redes de lojas, importadoras, exportadoras, representantes comerciais',
        'dores': [
            'Encontrar novos pontos de venda (PDVs) e redes de lojas para expandir distribuição em regiões novas',
            'Mapear atacadistas e distribuidoras que compram em volume mas não estão em cadastros públicos facilmente',
            'Prospectar representantes comerciais ativos em territórios onde não há cobertura própria',
            'Manter visibilidade de novas lojas abrindo (oportunidade de first-mover com produto/serviço)',
        ],
        'msg_exemplo': 'Olá [Nome], vi que a [Empresa] é uma distribuidora de [produto] em [Região]. Ajudo empresas comerciais a encontrar novos PDVs e atacadistas para expandir território — o sistema entrega lista com contato direto do comprador. Posso mostrar em 5 minutos como funciona?',
        'faq': [
            ('O TurboVenda encontra lojas e pontos de venda?', 'Sim. Varejistas, redes, lojas de bairro, e-commerces — qualquer negócio com presença online. Você define o tipo de comércio e a região desejada.'),
            ('Serve para distribuidoras que querem expandir carteira?', 'Perfeitamente. Defina termos como "pet shops em Santa Catarina" ou "farmácias no interior de SP" e receba contatos do proprietário ou comprador.'),
            ('Consigo encontrar representantes comerciais?', 'Sim. Busque por "representante comercial" + segmento + região. O sistema encontra representantes com registro e contato disponível publicamente.'),
        ],
    },
]


@app.route('/para/<slug>')
def segmento_page(slug):
    seg = next((s for s in SEGMENTOS if s['slug'] == slug), None)
    if not seg:
        return render_template('404.html'), 404
    return render_template('segmento.html', seg=seg, segmentos=SEGMENTOS, ga_id=GA_MEASUREMENT_ID)


# Data da última revisão das páginas fixas. O lastmod era sempre "hoje", e o
# Google passa a ignorar o lastmod de um site inteiro quando ele não bate com
# mudanças reais. Atualize ao mexer no texto dessas páginas.
_SITE_REVISADO_EM = '2026-10-17'


def _static_sitemap_urls():
    rev = _SITE_REVISADO_EM
    ult_post = max(p['data'] for p in BLOG_POSTS)
    urls = [
        ('https://www.turbovenda.com.br/', rev, 'weekly', '1.0'),
        ('https://www.turbovenda.com.br/cadastro', rev, 'monthly', '0.8'),
        ('https://www.turbovenda.com.br/blog', ult_post, 'weekly', '0.9'),
        ('https://www.turbovenda.com.br/precos', rev, 'monthly', '0.8'),
        ('https://www.turbovenda.com.br/termos', rev, 'yearly', '0.3'),
        ('https://www.turbovenda.com.br/privacidade', rev, 'yearly', '0.3'),
        ('https://www.turbovenda.com.br/empresas', None, 'weekly', '0.8'),
        ('https://www.turbovenda.com.br/empresas/sobre-os-dados', rev, 'yearly', '0.5'),
    ]
    for p in BLOG_POSTS:
        urls.append((
            f"https://www.turbovenda.com.br/blog/{p['slug']}",
            p['data'], 'monthly', '0.7'
        ))
    for s in SEGMENTOS:
        urls.append((
            f"https://www.turbovenda.com.br/para/{s['slug']}",
            rev, 'monthly', '0.8'
        ))
    urls.append(('https://www.turbovenda.com.br/ferramentas', rev, 'monthly', '0.9'))
    for f in FERRAMENTAS:
        urls.append((f"https://www.turbovenda.com.br/ferramentas/{f['slug']}",
                     rev, 'monthly', '0.9'))
    urls.append(('https://www.turbovenda.com.br/imprensa', rev, 'monthly', '0.5'))
    for v in _videos.VIDEOS:
        urls.append((f"https://www.turbovenda.com.br/videos/{v['slug']}", v['publicado'], 'monthly', '0.6'))
    rel = _relatorio_dados()
    if rel:
        urls.append((f'https://www.turbovenda.com.br{RELATORIO_URL}',
                     rel['gerado_em'].date().isoformat(), 'monthly', '0.8'))
    urls.append(('https://www.turbovenda.com.br/alternativas', rev, 'monthly', '0.7'))
    for a in ALTERNATIVAS:
        urls.append((f"https://www.turbovenda.com.br/alternativas/{a['slug']}",
                     a['consultado_em'], 'monthly', '0.7'))
    return urls


def _render_urlset(urls):
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for loc, lastmod, freq, pri in urls:
        xml += (f'  <url>\n    <loc>{loc}</loc>\n'
                + (f'    <lastmod>{lastmod}</lastmod>\n' if lastmod else '') +
                f'    <changefreq>{freq}</changefreq>\n'
                f'    <priority>{pri}</priority>\n  </url>\n')
    xml += '</urlset>\n'
    return app.response_class(xml, mimetype='application/xml')


@app.route('/sitemap.xml')
def sitemap_xml():
    """Sitemap index quando há páginas pSEO; senão urlset legado."""
    pseo_urls = _pseo_sitemap_urls()
    if not pseo_urls:
        return _render_urlset(_static_sitemap_urls())
    n_chunks = (len(pseo_urls) + PSEO_SITEMAP_CHUNK - 1) // PSEO_SITEMAP_CHUNK
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    xml += ('  <sitemap>\n    <loc>https://www.turbovenda.com.br/sitemap-pages.xml</loc>\n'
            '  </sitemap>\n')
    for i in range(1, n_chunks + 1):
        xml += (f'  <sitemap>\n    <loc>https://www.turbovenda.com.br/sitemap-empresas-{i}.xml</loc>\n'
                '  </sitemap>\n')
    for loc in (_sitemaps_crescimento() if _sitemaps_crescimento else []):
        xml += f'  <sitemap>\n    <loc>{loc}</loc>\n  </sitemap>\n'
    xml += '</sitemapindex>\n'
    return app.response_class(xml, mimetype='application/xml')


@app.route('/sitemap-pages.xml')
def sitemap_pages_xml():
    return _render_urlset(_static_sitemap_urls())


@app.route('/sitemap-empresas-<int:n>.xml')
def sitemap_empresas_xml(n):
    pseo_urls = _pseo_sitemap_urls()
    inicio = (n - 1) * PSEO_SITEMAP_CHUNK
    chunk = pseo_urls[inicio:inicio + PSEO_SITEMAP_CHUNK]
    if n < 1 or not chunk:
        return render_template('404.html'), 404
    # lastmod = data da base da Receita no banco, não "hoje": só muda quando
    # os dados mudam, e aí o Google sabe que vale rastrear de novo
    lastmod = _pseo_data_base()
    return _render_urlset([(u, lastmod, 'monthly', '0.7') for u in chunk])


_pseo_base_cache = {'em': 0.0, 'data': None}


def _pseo_data_base():
    """Data da base da Receita carregada (abertura mais recente), ou None."""
    agora = time.time()
    if agora - _pseo_base_cache['em'] < 6 * 3600:
        return _pseo_base_cache['data']
    # Pela mesma porta das outras consultas pSEO: funciona no Postgres de
    # produção e no SQLite de desenvolvimento (PSEO_SQLITE)
    hoje = _dt.date.today().isoformat()
    linhas = _pseo_query('SELECT max(data_abertura) AS d FROM empresas_publicas '
                         'WHERE data_abertura <= %s', (hoje,))
    d = linhas[0]['d'] if linhas else None
    data = (d.isoformat() if hasattr(d, 'isoformat') else str(d)[:10]) if d else None
    _pseo_base_cache.update(em=agora, data=data)
    return data


_INDEXNOW_KEY = 'b4f7e2a1c9d84f6e8a3b5c7d9e1f0a2b'


def _llms_resumo():
    return (
        "# TurboVenda\n"
        "> Plataforma de prospecção B2B automática com IA\n\n"
        "## O que é\n"
        "TurboVenda é um SaaS que automatiza a prospecção comercial B2B.\n"
        "Encontra leads qualificados por segmento, cidade e palavras-chave,\n"
        "envia e-mails e WhatsApp personalizados com IA, e gerencia o pipeline\n"
        "comercial em um CRM com Kanban visual.\n\n"
        "## Público-alvo\n"
        "Equipes comerciais e vendedores B2B de PMEs brasileiras.\n\n"
        "## Funcionalidades principais\n"
        "- Prospecção automática (Google Maps, LinkedIn, buscadores)\n"
        "- CRM com pipeline Kanban\n"
        "- E-mail marketing com IA (personalização por lead)\n"
        "- WhatsApp Business integrado\n"
        "- Agendamento automático de reuniões\n"
        "- Relatórios e métricas de conversão\n\n"
        "## Planos\n"
        "- Grátis: 50 leads\n"
        "- Starter (R$97/mês): 500 leads/mês\n"
        "- Pro (R$297/mês): Leads ilimitados + WhatsApp + prioridade\n\n"
        "## Links\n"
        "- Site: https://www.turbovenda.com.br\n"
        "- Criar conta: https://www.turbovenda.com.br/cadastro\n"
        "- Blog: https://www.turbovenda.com.br/blog\n"
        "- Preços: https://www.turbovenda.com.br/precos\n"
        "- Empresas por segmento e cidade (dados abertos CNPJ): "
        "https://www.turbovenda.com.br/empresas\n"
        "- Ferramentas grátis sem login (lista de empresas por cidade e CNAE, "
        "gerador de mensagem de prospecção com IA, calculadora de leads): "
        "https://www.turbovenda.com.br/ferramentas\n"
        "- Comparativos com Econodata, Speedio, Leads2b e Apollo: "
        "https://www.turbovenda.com.br/alternativas\n"
        "- Empresas ativas no Brasil por estado, ano de abertura e segmento (relatório): "
        "https://www.turbovenda.com.br/dados/empresas-ativas-no-brasil\n"
        "- CNAE: descrição oficial do IBGE e empresas ativas por código, estado e cidade: "
        "https://www.turbovenda.com.br/cnae\n"
        "- Modelos prontos (e-mail, WhatsApp, ligação, proposta, planilha): "
        "https://www.turbovenda.com.br/modelos\n"
        "- Glossário de vendas B2B: https://www.turbovenda.com.br/glossario\n"
        "- Comparativos de ferramentas de prospecção: https://www.turbovenda.com.br/comparar\n"
        "- Ferramentas grátis: diagnóstico de prospecção, calculadora de CAC e LTV, ICP com dados da Receita, "
        "cadência, checklist LGPD, consulta CNAE, funil de vendas, planilha de prospecção: "
        "https://www.turbovenda.com.br/ferramentas\n"
        "- Sobre e política editorial: https://www.turbovenda.com.br/sobre\n"
        "- Conteúdo completo (ferramentas, comparativos e artigos em texto): "
        "https://www.turbovenda.com.br/llms-full.txt\n"
    )


@app.route('/llms.txt')
def llms_txt():
    return app.response_class(_llms_resumo(), mimetype='text/plain')


def _texto_limpo(html_):
    """HTML de artigo → texto corrido em Markdown simples."""
    import html as _html
    t = re.sub(r'<h([23])[^>]*>', lambda m: '\n' + '#' * (int(m.group(1)) + 1) + ' ', html_ or '')
    t = re.sub(r'<li[^>]*>', '\n- ', t)
    t = re.sub(r'<(br|/p|/h[1-6]|/li|/tr|/ul|/ol|/table)[^>]*>', '\n', t)
    t = re.sub(r'<[^>]+>', '', t)
    t = _html.unescape(t)
    t = re.sub(r'[ \t]+', ' ', t)
    return re.sub(r'\n\s*\n+', '\n\n', t).strip()


@lru_cache(maxsize=1)
def _llms_completo():
    """Índice do llms.txt + o conteúdo das páginas-chave em texto limpo,
    para assistentes de IA lerem o site sem precisar renderizar HTML."""
    partes = [_llms_resumo().rstrip(), '', '# Ferramentas grátis (sem login)']
    for f in FERRAMENTAS:
        partes += [f"\n## {f['nome']}", f"{_SITE}/ferramentas/{f['slug']}", f['resumo']]
    partes += ['', '# Comparativos com concorrentes']
    for a in ALTERNATIVAS:
        partes += [f"\n## {a['h1']}", f"{_SITE}/alternativas/{a['slug']}",
                   f"Preços e recursos conferidos em {a['consultado_em']}.", a['resumo']]
    partes += ['', '# Prospecção por segmento']
    for seg in SEGMENTOS:
        partes += [f"\n## Prospecção B2B para {seg['nome']}", f"{_SITE}/para/{seg['slug']}",
                   seg['desc']]
    partes += ['', '# Dados de empresas',
               'Páginas com contagem de empresas ativas por segmento, estado e cidade, feitas '
               f'com os dados abertos do CNPJ publicados pela Receita Federal: {_SITE}/empresas '
               f'(fonte e metodologia: {_SITE}/empresas/sobre-os-dados).',
               f'Relatório com as empresas ativas no Brasil por estado, ano de abertura, '
               f'segmento e porte, com gráficos para incorporar: {_SITE}/dados/empresas-ativas-no-brasil. '
               f'Kit de imprensa: {_SITE}/imprensa.',
               '', '# Artigos do blog']
    for post in BLOG_POSTS:
        partes += [f"\n## {post['titulo']}", f"{_SITE}/blog/{post['slug']}",
                   f"Publicado em {post['data']}.", post['desc'], '',
                   _texto_limpo(post.get('conteudo', ''))]
    return '\n'.join(partes) + '\n'


@app.route('/llms-full.txt')
def llms_full_txt():
    return app.response_class(_llms_completo(), mimetype='text/plain')


@app.route(f'/{_INDEXNOW_KEY}.txt')
def indexnow_key():
    return app.response_class(_INDEXNOW_KEY, mimetype='text/plain')


def _todas_urls_sitemap():
    """(url, lastmod) de tudo o que está nos sitemaps."""
    urls = [(u, lm) for u, lm, _, _ in _static_sitemap_urls()]
    # Mesmo lastmod do sitemap: quando a base da Receita muda, o IndexNow
    # reenvia as programáticas (antes iam com None e nunca eram reavisadas)
    base = _pseo_data_base()
    urls += [(u, base) for u in _pseo_sitemap_urls()]
    if _urls_crescimento:
        urls += [(u, lm) for u, lm, _ in _urls_crescimento()]
    return dict(urls)


# IndexNow em fluxo ("streaming"): poucas URLs por envio, espaçadas no tempo.
# Em 09/11/2026 o Bing Webmaster marcou "IndexNow is in batch mode" (moderado)
# porque o deploy mandava milhares de URLs de uma vez, em lotes de 1.000.
INDEXNOW_POR_ENVIO = 10
INDEXNOW_INTERVALO = 60       # segundos entre um envio e o próximo
INDEXNOW_REVISAO = 30 * 60    # fila vazia: procura páginas novas/alteradas
_INDEXNOW_TRAVA = 7700503     # pg advisory lock (funil 7700501, medição 7700502)


def _indexnow_enviar(urls):
    """Um POST ao IndexNow (Bing, Yandex, Seznam...). Devolve o status HTTP
    (200/202 = aceito) ou o texto do erro."""
    import requests as http
    payload = {
        "host": "www.turbovenda.com.br",
        "key": _INDEXNOW_KEY,
        "keyLocation": f"https://www.turbovenda.com.br/{_INDEXNOW_KEY}.txt",
        "urlList": list(urls),
    }
    try:
        return http.post('https://api.indexnow.org/indexnow',
                         json=payload, timeout=20).status_code
    except Exception as e:
        return str(e)


def _indexnow_pendencias(forcar=False):
    """[(url, lastmod)] que falta avisar: URLs novas ou com lastmod diferente
    do último envio aceito, páginas fixas antes das programáticas.
    forcar=True apaga o histórico e põe tudo de volta na fila."""
    if not DATABASE_URL:
        return []
    atuais = _todas_urls_sitemap()
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS indexnow_enviados ("
                  "url TEXT PRIMARY KEY, lastmod TEXT, "
                  "enviado_em TIMESTAMPTZ DEFAULT now())")
        if forcar:
            c.execute("DELETE FROM indexnow_enviados")
        conn.commit()
        c.execute("SELECT url, lastmod FROM indexnow_enviados")
        antes = {r['url']: r['lastmod'] or '' for r in c.fetchall()}
    finally:
        conn.close()
    return [(u, lm or '') for u, lm in atuais.items()
            if antes.get(u) != (lm or '')]


def _indexnow_enviar_grupo(grupo):
    """Envia um grupo pequeno e grava as URLs aceitas. A trava evita que os
    dois containers da troca de versão mandem o mesmo grupo, e a releitura
    dentro dela descarta o que o outro já enviou."""
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute("SELECT pg_try_advisory_xact_lock(%s) AS ok", (_INDEXNOW_TRAVA,))
        if not c.fetchone()['ok']:
            return 'ocupado'
        c.execute("SELECT url, lastmod FROM indexnow_enviados WHERE url = ANY(%s)",
                  ([u for u, _ in grupo],))
        ja = {r['url']: r['lastmod'] or '' for r in c.fetchall()}
        grupo = [(u, lm) for u, lm in grupo if ja.get(u) != lm]
        if not grupo:
            return 'ja_enviado'
        status = _indexnow_enviar([u for u, _ in grupo])
        if status in (200, 202):
            psycopg2.extras.execute_values(
                c, "INSERT INTO indexnow_enviados (url, lastmod) VALUES %s "
                   "ON CONFLICT (url) DO UPDATE SET lastmod = EXCLUDED.lastmod,"
                   " enviado_em = now()", grupo)
        conn.commit()
        return status
    finally:
        conn.close()


def _indexnow_rodada(dormir=time.sleep):
    """Esvazia a fila em grupos de INDEXNOW_POR_ENVIO, um a cada
    INDEXNOW_INTERVALO segundos. Para depois de 5 falhas seguidas (IndexNow
    fora do ar): o resto fica para a próxima revisão. Devolve (aceitas, fila)."""
    fila = _indexnow_pendencias()
    if not fila:
        return 0, 0
    logger.info(f'IndexNow: {len(fila)} URLs na fila, {INDEXNOW_POR_ENVIO} '
                f'por envio a cada {INDEXNOW_INTERVALO} s')
    aceitas = falhas = 0
    for i in range(0, len(fila), INDEXNOW_POR_ENVIO):
        grupo = fila[i:i + INDEXNOW_POR_ENVIO]
        status = _indexnow_enviar_grupo(grupo)
        if status in ('ocupado', 'ja_enviado'):
            continue
        if status in (200, 202):
            aceitas += len(grupo)
            falhas = 0
        else:
            falhas += 1
            logger.warning(f'IndexNow: envio recusado ({status})')
            if falhas >= 5:
                break
        dormir(INDEXNOW_INTERVALO)
    logger.info(f'IndexNow: rodada terminou, {aceitas} de {len(fila)} aceitas')
    return aceitas, len(fila)


def _indexnow_loop():
    time.sleep(90)  # app no ar, chave servida e contagens pSEO carregadas
    while True:
        try:
            _indexnow_rodada()
        except Exception as e:
            logger.warning(f'IndexNow falhou: {e}')
        time.sleep(INDEXNOW_REVISAO)


if DATABASE_URL and os.environ.get('RAILWAY_ENVIRONMENT_ID'):
    threading.Thread(target=_indexnow_loop, daemon=True).start()


@app.route('/admin/indexnow', methods=['POST'])
def admin_indexnow():
    """Mostra o tamanho da fila; ?tudo=1 põe todas as URLs de volta na fila
    (saem aos poucos, na próxima revisão)."""
    if not session.get('admin_auth'):
        return jsonify({'error': 'unauthorized'}), 401
    fila = _indexnow_pendencias(forcar=request.args.get('tudo') == '1')
    return jsonify({'na_fila': len(fila), 'por_envio': INDEXNOW_POR_ENVIO,
                    'intervalo_s': INDEXNOW_INTERVALO})


# =============================================================================
# pSEO — /empresas/{cnae}/{municipio-uf} com dados abertos CNPJ (Receita)
# =============================================================================

# Rollout gate: nº máx. de páginas de cidade no sitemap/índice (por contagem desc)
MAX_PSEO_PAGES = int(os.environ.get('MAX_PSEO_PAGES', '10000'))
PSEO_SITEMAP_CHUNK = 5000
PSEO_MIN_EMPRESAS = 8       # < 8  -> 404
PSEO_MIN_INDEX = 15         # 8-14 -> noindex,follow | >= 15 -> indexável
_PSEO_SQLITE = os.environ.get('PSEO_SQLITE', '')  # SÓ dev local (fallback)
_PSEO_BASE = 'https://www.turbovenda.com.br'


def _pseo_query(sql, params=(), levantar=False):
    """Consulta a empresas_publicas. Postgres em produção; SQLite só em dev
    (env PSEO_SQLITE) para rodar o app localmente sem Postgres."""
    try:
        if _PSEO_SQLITE:
            import sqlite3
            conn = sqlite3.connect(_PSEO_SQLITE)
            conn.row_factory = sqlite3.Row
            try:
                cur = conn.execute(sql.replace('%s', '?'), params)
                return [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
        if not DATABASE_URL:
            return []
        conn = _conn()
        try:
            c = conn.cursor()
            c.execute(sql, params)
            return [dict(r) for r in c.fetchall()]
        finally:
            conn.close()
    except Exception as e:
        if levantar:
            raise
        logger.error(f'pseo query error: {e}')
        return []


# Contar 6,7 mi de CNPJs por CNAE x cidade leva ~9 s no Neon. Feito dentro da
# requisição (como antes), travava o site inteiro a cada 15 min — home medida
# em 18,9 s. As contagens ficam prontas em visões materializadas, e o cache em
# memória é recarregado em segundo plano: nenhum visitante espera a consulta.
_PSEO_MVS = (
    ("pseo_resumo_cnae_cidade",
     "SELECT cnae_principal AS cnae, municipio, uf, COUNT(*)::int AS n "
     "FROM empresas_publicas WHERE situacao = '02' "
     "GROUP BY cnae_principal, municipio, uf",
     ("cnae, uf, municipio", "uf, municipio")),
    ("pseo_resumo_cidade",
     "SELECT municipio, uf, COUNT(*)::int AS n FROM empresas_publicas "
     "WHERE situacao = '02' GROUP BY municipio, uf",
     ("uf, municipio",)),
)
_PSEO_RECARGA_S = 6 * 3600
_pseo_cache = {'ts': 0.0, 'data': None}
_pseo_lock = threading.Lock()
_pseo_recarregando = threading.Event()


def _pseo_garantir_mvs(refresh=False):
    """Cria as visões materializadas se faltarem (1ª vez ~30 s) ou atualiza
    (refresh=True, depois de uma nova ingestão da Receita)."""
    if _PSEO_SQLITE or not DATABASE_URL:
        return
    conn = psycopg2.connect(DATABASE_URL)
    try:
        conn.autocommit = True
        c = conn.cursor()
        for nome, sql, indices in _PSEO_MVS:
            c.execute(f"CREATE MATERIALIZED VIEW IF NOT EXISTS {nome} AS {sql}")
            for i, cols in enumerate(indices):
                c.execute(f"CREATE INDEX IF NOT EXISTS {nome}_i{i} "
                          f"ON {nome} ({cols})")
            if refresh:
                c.execute(f"REFRESH MATERIALIZED VIEW {nome}")
    finally:
        conn.close()


def _pseo_ler_contagens():
    """(linhas CNAE x cidade dos segmentos B2B, totais por cidade)."""
    codigos = [s['codigo'] for s in CNAE_B2B]
    if _PSEO_SQLITE:
        rows = [r for r in _pseo_query(
            "SELECT cnae_principal AS cnae, municipio, uf, COUNT(*) AS n "
            "FROM empresas_publicas WHERE situacao = '02' "
            "GROUP BY cnae_principal, municipio, uf")
            if str(r['cnae']) in CNAE_POR_CODIGO]
        cidades = _pseo_query(
            "SELECT municipio, uf, COUNT(*) AS n FROM empresas_publicas "
            "WHERE situacao = '02' GROUP BY municipio, uf")
        return rows, cidades
    try:
        rows = _pseo_query(
            "SELECT cnae, municipio, uf, n FROM pseo_resumo_cnae_cidade "
            "WHERE cnae = ANY(%s)", (codigos,), levantar=True)
        cidades = _pseo_query(
            "SELECT municipio, uf, n FROM pseo_resumo_cidade", levantar=True)
        return rows, cidades
    except Exception as e:
        # Visões ainda não criadas (primeiro deploy): consulta direta, lenta
        logger.warning(f'pseo: visões materializadas indisponíveis ({e})')
        rows = _pseo_query(
            "SELECT cnae_principal AS cnae, municipio, uf, COUNT(*) AS n "
            "FROM empresas_publicas WHERE situacao = '02' "
            "AND cnae_principal = ANY(%s) GROUP BY cnae_principal, municipio, uf",
            (codigos,))
        cidades = _pseo_query(
            "SELECT municipio, uf, COUNT(*) AS n FROM empresas_publicas "
            "WHERE situacao = '02' GROUP BY municipio, uf")
        return rows, cidades


def _pseo_recarregar():
    try:
        data = _pseo_montar(*_pseo_ler_contagens())
        if data['combos']:
            _pseo_cache['data'] = data
            _pseo_cache['ts'] = time.time()
        elif _pseo_cache['data'] is None:
            # Banco fora do ar: serve vazio e tenta de novo em 1 min
            _pseo_cache['data'] = data
            _pseo_cache['ts'] = time.time() - _PSEO_RECARGA_S + 60
    except Exception as e:
        logger.error(f'pseo: recarga falhou: {e}')
    finally:
        _pseo_recarregando.clear()


def _pseo_recarregar_async():
    if not _pseo_recarregando.is_set():
        _pseo_recarregando.set()
        threading.Thread(target=_pseo_recarregar, daemon=True).start()


def _pseo_agg():
    """Contagens por CNAE x cidade, sempre da memória. Só a 1ª carga do
    processo é síncrona (lê a visão pronta, ~1 s); depois recarrega em
    segundo plano a cada 6 h servindo o dado anterior enquanto isso."""
    if _pseo_cache['data'] is None:
        with _pseo_lock:
            if _pseo_cache['data'] is None:
                _pseo_recarregando.set()
                _pseo_recarregar()
    elif time.time() - _pseo_cache['ts'] > _PSEO_RECARGA_S:
        _pseo_recarregar_async()
    return _pseo_cache['data']


def _pseo_montar(rows, cidades_rows):
    combos = {}      # (cnae_slug, mun_slug) -> combo
    cidades = {}     # mun_slug -> {'municipio','uf','total'}
    por_cnae = {}    # cnae_slug -> {'total', 'cidades': [combos ordenados]}
    por_cidade = {}  # mun_slug -> [combos ordenados]
    for r in rows:
        info = CNAE_POR_CODIGO.get(str(r['cnae']))
        if not info or not r['municipio'] or not r['uf']:
            continue
        mun_slug = slugify(f"{r['municipio']}-{r['uf']}")
        # 'municipio' é o nome de exibição (com acento); consultas ao banco
        # usam 'municipio_db', gravado como veio da Receita
        combo = {'cnae_slug': info['slug'], 'cnae': str(r['cnae']),
                 'municipio': nome_municipio(r['municipio'], r['uf']),
                 'municipio_db': r['municipio'], 'uf': r['uf'],
                 'mun_slug': mun_slug, 'n': int(r['n'])}
        combos[(info['slug'], mun_slug)] = combo
        cid = cidades.setdefault(mun_slug, {'municipio': combo['municipio'],
                                            'uf': r['uf'], 'total': 0})
        cid['total'] += combo['n']
        pc = por_cnae.setdefault(info['slug'], {'total': 0, 'cidades': []})
        pc['total'] += combo['n']
        pc['cidades'].append(combo)
        por_cidade.setdefault(mun_slug, []).append(combo)
    for pc in por_cnae.values():
        pc['cidades'].sort(key=lambda c: -c['n'])
    for lst in por_cidade.values():
        lst.sort(key=lambda c: -c['n'])
    ranked = sorted((c for c in combos.values() if c['n'] >= PSEO_MIN_INDEX),
                    key=lambda c: -c['n'])
    sitemap_set = {(c['cnae_slug'], c['mun_slug'])
                   for c in ranked[:MAX_PSEO_PAGES]}
    # Total de CNPJs ativos da cidade em todas as atividades (não só B2B) e
    # ranking das cidades de cada UF por esse total
    total_cidade, ranking_uf = {}, {}
    for r in cidades_rows:
        if r['municipio'] and r['uf']:
            ms = slugify(f"{r['municipio']}-{r['uf']}")
            total_cidade[ms] = int(r['n'])
            ranking_uf.setdefault(r['uf'], []).append(ms)
    for lst in ranking_uf.values():
        lst.sort(key=lambda ms: -total_cidade[ms])
    return {'combos': combos, 'cidades': cidades, 'por_cnae': por_cnae,
            'por_cidade': por_cidade, 'ranked': ranked,
            'sitemap_set': sitemap_set, 'total_cidade': total_cidade,
            'ranking_uf': ranking_uf}


def _pseo_sitemap_urls():
    """URLs pSEO indexáveis: páginas CNAE + top cidades (cap). O hub e a
    página sobre os dados ficam no sitemap-pages."""
    agg = _pseo_agg()
    if not agg['sitemap_set']:
        return []
    # Todo hub de segmento indexável entra, não só os que têm cidade no topo:
    # abate de aves, frigoríficos e outros ficavam linkados e fora do sitemap
    cnaes_no_ar = sorted(cs for cs, pc in agg['por_cnae'].items()
                         if pc['total'] >= PSEO_MIN_INDEX)
    urls = [f'{_PSEO_BASE}/empresas/{cs}' for cs in cnaes_no_ar]
    for cs in cnaes_no_ar:
        urls += [f"{_PSEO_BASE}/empresas/{cs}/estado/{e['uf'].lower()}"
                 for e in _pseo_estados_do_cnae(agg, cs)
                 if _pseo_estado_ok(e) and e['total'] >= PSEO_ESTADO_INDEX]
    hubs = [ms for ms, combos in agg['por_cidade'].items()
            if sum(1 for c in combos if c['n'] >= PSEO_MIN_EMPRESAS)
            >= PSEO_CIDADE_HUB_INDEX]
    hubs.sort(key=lambda ms: -agg['cidades'][ms]['total'])
    urls += [f'{_PSEO_BASE}/empresas/cidade/{ms}' for ms in hubs]
    urls += [f"{_PSEO_BASE}/empresas/{c['cnae_slug']}/{c['mun_slug']}"
             for c in agg['ranked'][:MAX_PSEO_PAGES]]
    return urls


def _pseo_aquecer():
    try:
        _pseo_garantir_mvs()
    except Exception as e:
        logger.warning(f'pseo: não criou as visões materializadas: {e}')
    _pseo_agg()
    _pseo_data_base()   # lastmod dos sitemaps pronto antes do Googlebot pedir


# Boot no Railway: carrega as contagens antes da primeira visita
if DATABASE_URL and os.environ.get('RAILWAY_ENVIRONMENT_ID'):
    threading.Thread(target=_pseo_aquecer, daemon=True).start()


def _pseo_stats(cnae, municipio, uf):
    """Estatísticas reais usadas no texto/FAQ da página de cidade."""
    portes = _pseo_query(
        "SELECT porte, COUNT(*) AS n FROM empresas_publicas "
        "WHERE cnae_principal = %s AND municipio = %s AND uf = %s "
        "AND situacao = '02' GROUP BY porte ORDER BY n DESC",
        (cnae, municipio, uf))
    bairros = _pseo_query(
        "SELECT bairro, COUNT(*) AS n FROM empresas_publicas "
        "WHERE cnae_principal = %s AND municipio = %s AND uf = %s "
        "AND situacao = '02' AND bairro IS NOT NULL AND bairro != '' "
        "GROUP BY bairro ORDER BY n DESC LIMIT 1",
        (cnae, municipio, uf))
    corte5 = (_dt.date.today() - _dt.timedelta(days=5 * 365)).isoformat()
    novas = _pseo_query(
        "SELECT COUNT(*) AS n FROM empresas_publicas "
        "WHERE cnae_principal = %s AND municipio = %s AND uf = %s "
        "AND situacao = '02' AND data_abertura >= %s",
        (cnae, municipio, uf, corte5))
    # Quantas têm telefone ou e-mail na base pública (só a contagem: o
    # contato em si nunca aparece na página)
    contato = _pseo_query(
        "SELECT COUNT(*) AS n FROM empresas_publicas "
        "WHERE cnae_principal = %s AND municipio = %s AND uf = %s AND situacao = '02' "
        "AND (COALESCE(telefone, '') <> '' OR COALESCE(email, '') <> '')",
        (cnae, municipio, uf))
    porte_top = None
    if portes:
        pt = max((p for p in portes if p['porte']), key=lambda p: p['n'],
                 default=None)
        if pt:
            porte_top = {'label': PORTE_LABELS.get(str(pt['porte']),
                                                   'Não informado'),
                         'n': int(pt['n'])}
    return {
        'porte_top': porte_top,
        'bairro_top': ({'nome': bairros[0]['bairro'], 'n': int(bairros[0]['n'])}
                       if bairros else None),
        'novas_5anos': int(novas[0]['n']) if novas else 0,
        'com_contato': int(contato[0]['n']) if contato else 0,
    }


_PSEO_ORDEM_PORTE = ("CASE porte WHEN '05' THEN 0 WHEN '03' THEN 1 WHEN '01' THEN 2 ELSE 3 END, "
                     "data_abertura, cnpj_basico")


def _pseo_saida():
    """Chaves de quem pediu para sair das nossas listas (canal_direto)."""
    if _PSEO_SQLITE or not DATABASE_URL:
        return frozenset()
    try:
        conn = _conn()
        try:
            c = conn.cursor()
            c.execute("SELECT to_regclass('public.prospects_saida') AS t")
            if not c.fetchone()['t']:
                return frozenset()
            c.execute('SELECT chave FROM prospects_saida')
            return frozenset(r['chave'] for r in c.fetchall())
        finally:
            conn.close()
    except Exception:
        return frozenset()


def _pseo_contatos(combo):
    """Os contatos que a primeira busca entrega para este segmento x cidade
    (primeira_busca.selecionar): até 20, sem MEI, sem telefone de contador."""
    candidatos = _pseo_query(
        "SELECT cnpj_basico, cnpj, razao_social, nome_fantasia, municipio, uf, bairro, "
        "cnae_principal, porte, data_abertura, telefone, telefone2, email "
        "FROM empresas_publicas WHERE cnae_principal = %s AND municipio = %s AND uf = %s "
        "AND situacao = '02' AND (COALESCE(telefone, '') <> '' OR COALESCE(email, '') <> '') "
        f"ORDER BY {_PSEO_ORDEM_PORTE} LIMIT %s",
        (combo['cnae'], combo['municipio_db'], combo['uf'], _primeira_busca.CANDIDATOS))
    for r in candidatos:
        r['municipio_exibicao'] = combo['municipio']
    tels = _primeira_busca.telefones_para_conferir(candidatos)
    uso = {}
    if tels:
        marcas = ', '.join(['%s'] * len(tels))
        for r in _pseo_query(
                f"SELECT t, COUNT(*) AS n FROM (SELECT telefone AS t FROM empresas_publicas "
                f"WHERE telefone IN ({marcas}) UNION ALL SELECT telefone2 AS t FROM empresas_publicas "
                f"WHERE telefone2 IN ({marcas})) x GROUP BY t", tuple(tels) * 2):
            uso[r['t']] = int(r['n'])
        # telefone que a consulta não devolveu (falhou): não dá para garantir que é da empresa
        if not uso:
            uso = {t: 2 for t in tels}
    return _primeira_busca.selecionar(candidatos, uso, _pseo_saida())


# Cada página de segmento x cidade junta 6 consultas; a base é congelada (a
# carga da Receita muda poucas vezes por ano): guarda o resultado por 6 h
_pseo_pagina_cache = {}
_PSEO_PAGINA_MAX = 4000


def _pseo_dados_combo(combo):
    """Estatísticas, amostra de nomes e quantos contatos a 1ª busca entrega."""
    chave = (combo['cnae'], combo['municipio_db'], combo['uf'])
    item = _pseo_pagina_cache.get(chave)
    if item and time.time() - item[0] < _PSEO_RECARGA_S:
        return item[1]
    stats = _pseo_stats(*chave)
    linhas = _pseo_query(
        "SELECT cnpj_basico, razao_social, nome_fantasia, porte, data_abertura "
        "FROM empresas_publicas WHERE cnae_principal = %s AND municipio = %s AND uf = %s "
        f"AND situacao = '02' ORDER BY {_PSEO_ORDEM_PORTE} LIMIT 60", chave)
    dados = {'stats': stats, 'nomes': _primeira_busca.amostra_nomes(linhas),
             'contatos': len(_pseo_contatos(combo)) if stats['com_contato'] else 0}
    if len(_pseo_pagina_cache) >= _PSEO_PAGINA_MAX:
        _pseo_pagina_cache.clear()
    _pseo_pagina_cache[chave] = (time.time(), dados)
    return dados


def _seg_minusculo(seg):
    """'Distribuidoras de bebidas' -> 'distribuidoras de bebidas' (TI fica TI)."""
    rotulo = seg.get('label') or seg['nome']
    return rotulo[:1].lower() + rotulo[1:]


def _pseo_texto(seg, combo, stats, vizinhos):
    """Texto para quem VENDE para o segmento (ciclo tv-paginas-vendedor,
    08/12/2026): 120-200 palavras com números reais, 4 versões de cada frase
    escolhidas pelo hash do slug (nunca igual entre páginas)."""
    h = int(hashlib.md5(
        f"{seg['slug']}|{combo['mun_slug']}".encode()).hexdigest(), 16)
    mun, uf, n = combo['municipio'], combo['uf'], combo['n']
    nome, label = seg['nome'], _seg_minusculo(seg)

    intro = [
        f"Quem vende para {label} encontra em {mun} - {uf} {n} empresas ativas de {nome}, segundo os dados abertos do CNPJ da Receita Federal. Esta página resume esse mercado para quem vai prospectar: quantas são, quantas têm contato público, o porte e onde ficam.",
        f"Segundo os dados abertos do CNPJ da Receita Federal, {mun} - {uf} tem {n} empresas ativas de {nome}. Para montar uma lista de prospecção, o que importa é quantas dá para contatar e qual o perfil delas, e é isso que os números abaixo mostram.",
        f"O mercado de {nome} em {mun} - {uf} soma {n} CNPJs ativos na base oficial da Receita Federal. Para o time comercial que vende para {label}, é um território {do_uf(uf)} com números que ajudam a dimensionar a prospecção antes do primeiro contato.",
        f"Há {n} empresas ativas de {nome} em {mun} - {uf}, conforme os dados públicos do CNPJ da Receita Federal. Se você vende para {label}, esta é a base para a sua lista de prospecção na cidade: tamanho do mercado, contatos disponíveis e perfil das empresas.",
    ]
    contato_txts = []
    if stats.get('com_contato'):
        cc = stats['com_contato']
        contato_txts = [
            f"Dessas, {cc} têm telefone ou e-mail informado no cadastro público, o ponto de partida da abordagem.",
            f"{cc} delas têm telefone ou e-mail no cadastro da Receita, o que permite começar a prospecção sem garimpo manual.",
            f"No cadastro público, {cc} empresas trazem telefone ou e-mail, contatos que podem entrar direto na sua lista.",
            f"Telefone ou e-mail aparece no cadastro de {cc} dessas empresas, um bom volume para a primeira rodada de contatos.",
        ]
    porte_txts = []
    if stats['porte_top']:
        pl, pn = stats['porte_top']['label'], stats['porte_top']['n']
        porte_txts = [
            f"O porte predominante é {pl}: são {pn} das {n} empresas do segmento na cidade, o que ajuda a calibrar o discurso comercial e o ticket da proposta.",
            f"Entre elas, {pn} são classificadas como {pl}, o perfil mais comum do segmento na cidade e um dado útil para definir a oferta.",
            f"Em porte, destaque para {pl}, com {pn} empresas: informação para segmentar a oferta antes do primeiro contato.",
            f"A classificação de porte mais frequente é {pl} ({pn} empresas), o tamanho típico do cliente que você vai encontrar por lá.",
        ]
    bairro_txts = []
    if stats['bairro_top']:
        bn, bq = stats['bairro_top']['nome'], stats['bairro_top']['n']
        bairro_txts = [
            f"Geograficamente, o bairro {bn} lidera com {bq} empresas registradas do segmento.",
            f"O endereço mais comum é o bairro {bn}, com {bq} CNPJs do segmento.",
            f"Dentro da cidade, {bn} é o bairro com mais empresas do ramo: {bq} no total.",
            f"A maior concentração está no bairro {bn}, que reúne {bq} dessas empresas.",
        ]
    viz_txts = []
    if len(vizinhos) >= 2:
        v1, v2 = vizinhos[0], vizinhos[1]
        viz_txts = [
            f"Na comparação regional, {v1['municipio']} - {v1['uf']} tem {v1['n']} empresas do mesmo segmento e {v2['municipio']} - {v2['uf']} tem {v2['n']}: ampliar o raio de prospecção aumenta a lista.",
            f"Perto dali, o mesmo CNAE soma {v1['n']} empresas em {v1['municipio']} - {v1['uf']} e {v2['n']} em {v2['municipio']} - {v2['uf']}, opções para expandir o território.",
            f"Se a meta pedir volume, vale somar as vizinhas: {v1['municipio']} - {v1['uf']} ({v1['n']} empresas) e {v2['municipio']} - {v2['uf']} ({v2['n']}) no mesmo segmento.",
            f"Para comparação, {v1['municipio']} - {v1['uf']} registra {v1['n']} e {v2['municipio']} - {v2['uf']} registra {v2['n']} empresas ativas do mesmo CNAE.",
        ]
    fecho = [
        f"No TurboVenda, a lista dessas {n} empresas vira prospecção: os contatos do cadastro público entram no seu painel assim que a conta é criada, e o robô segue buscando site, telefone e o sócio de cada uma.",
        f"O TurboVenda transforma esses {n} CNPJs em lista de prospecção: entrega os primeiros contatos na criação da conta e escreve a mensagem de abordagem para e-mail e WhatsApp.",
        f"Em vez de copiar CNPJ por CNPJ, o TurboVenda organiza essas {n} empresas num CRM com funil, contatos de fontes públicas e mensagens de prospecção prontas para revisar e enviar.",
        f"São {n} empresas que compram de alguém na cidade. O TurboVenda entrega os primeiros contatos na hora e automatiza o resto da prospecção com IA, do primeiro contato ao acompanhamento.",
    ]

    partes = [intro[h % 4]]
    if contato_txts:
        partes.append(contato_txts[(h // 4) % 4])
    if porte_txts:
        partes.append(porte_txts[(h // 16) % 4])
    if bairro_txts:
        partes.append(bairro_txts[(h // 64) % 4])
    if viz_txts:
        partes.append(viz_txts[(h // 256) % 4])
    partes.append(fecho[(h // 1024) % 4])
    # 2 parágrafos: o mercado (intro, contato, porte) e a ação (bairro, vizinhos, fecho)
    corte = 3 if len(partes) >= 5 else 2
    return [' '.join(partes[:corte]), ' '.join(partes[corte:])]


def _pseo_404():
    return render_template('404.html'), 404


@app.route('/empresas')
def pseo_hub():
    agg = _pseo_agg()
    cnaes = []
    for seg in CNAE_B2B:
        pc = agg['por_cnae'].get(seg['slug'])
        if pc and pc['total'] > 0:
            cnaes.append({'seg': seg, 'total': pc['total']})
    cnaes.sort(key=lambda x: -x['total'])
    top_cidades = []
    for mun_slug, cid in sorted(agg['cidades'].items(),
                                key=lambda kv: -kv[1]['total'])[:20]:
        melhores = [c for c in agg['por_cidade'].get(mun_slug, [])
                    if c['n'] >= PSEO_MIN_EMPRESAS]
        top_cidades.append({
            'municipio': cid['municipio'], 'uf': cid['uf'],
            'total': cid['total'],
            'url': f"/empresas/cidade/{mun_slug}" if melhores else None})
    total_empresas = sum(x['total'] for x in cnaes)
    return render_template('empresas_hub.html', cnaes=cnaes,
                           top_cidades=top_cidades,
                           total_empresas=total_empresas,
                           ga_id=GA_MEASUREMENT_ID)


@app.route('/empresas/busca')
def pseo_busca():
    seg_slug = request.args.get('segmento', '').strip()
    cidade = request.args.get('cidade', '').strip()
    if seg_slug not in CNAE_POR_SLUG:
        # Só a cidade: leva para a página com todos os segmentos dela
        if cidade:
            agg = _pseo_agg()
            alvo = slugify(cidade)
            for ms, _cid in sorted(agg['cidades'].items(),
                                   key=lambda kv: -kv[1]['total']):
                if ms.startswith(alvo) and _pseo_cidade_hub_info(agg, ms)[1]:
                    return redirect(f'/empresas/cidade/{ms}')
        return redirect('/empresas')
    if cidade:
        agg = _pseo_agg()
        alvo = slugify(cidade)
        for c in agg['por_cnae'].get(seg_slug, {}).get('cidades', []):
            if c['n'] >= PSEO_MIN_EMPRESAS and c['mun_slug'].startswith(alvo):
                return redirect(f"/empresas/{seg_slug}/{c['mun_slug']}")
    return redirect(f'/empresas/{seg_slug}')


@app.route('/empresas/sobre-os-dados')
def pseo_sobre_dados():
    return render_template('empresas_sobre.html', ga_id=GA_MEASUREMENT_ID)


@app.route('/empresas/<cnae_slug>')
def pseo_cnae(cnae_slug):
    seg = CNAE_POR_SLUG.get(cnae_slug)
    if not seg:
        return _pseo_404()
    agg = _pseo_agg()
    pc = agg['por_cnae'].get(cnae_slug)
    if not pc or pc['total'] == 0:
        return _pseo_404()
    # Por estado: total, link para a página do estado e as maiores cidades
    # (a lista de todas as cidades fica na página do estado)
    ufs = []
    for d in _pseo_estados_do_cnae(agg, cnae_slug):
        ufs.append({**d, 'tem_pagina': _pseo_estado_ok(d),
                    'cidades': [{**c, 'tem_pagina': c['n'] >= PSEO_MIN_EMPRESAS}
                                for c in d['cidades'][:8]],
                    'n_cidades': len(d['cidades'])})
    return render_template('empresas_cnae.html', seg=seg, ufs=ufs,
                           robots_meta=('index, follow' if pc['total'] >= PSEO_MIN_INDEX
                                        else 'noindex, follow'),
                           total=pc['total'], total_fmt=_fmt_n(pc['total']),
                           n_ufs=len(ufs),
                           cnae_fmt=cnae_formatado(seg['codigo']),
                           ga_id=GA_MEASUREMENT_ID)


@app.route('/empresas/<cnae_slug>/<mun_slug>')
def pseo_cidade(cnae_slug, mun_slug):
    """Página segmento x cidade para quem VENDE para o segmento (ciclo
    tv-paginas-vendedor, 08/12/2026): "Lista de [segmento] em [cidade] para
    prospecção", contagens reais da base pública, amostra só com nomes de
    empresas (nunca telefone ou e-mail) e o botão "Baixe 20 contatos grátis",
    que leva ao cadastro com o segmento e a cidade. A URL, o canonical e o
    sitemap são os de antes; a lista paginada (?pagina=N) saiu e os
    endereços antigos de paginação voltam (301) para a página da cidade."""
    seg = CNAE_POR_SLUG.get(cnae_slug)
    if not seg:
        return _pseo_404()
    agg = _pseo_agg()
    combo = agg['combos'].get((cnae_slug, mun_slug))
    # QUALITY GATE: < 8 empresas -> 404
    if not combo or combo['n'] < PSEO_MIN_EMPRESAS:
        return _pseo_404()
    canonical = f'{_PSEO_BASE}/empresas/{cnae_slug}/{mun_slug}'
    if 'pagina' in request.args:
        return redirect(f'/empresas/{cnae_slug}/{mun_slug}', code=301)
    n = combo['n']
    mun, uf = combo['municipio'], combo['uf']

    dados = _pseo_dados_combo(combo)
    stats, nomes, contatos = dados['stats'], dados['nomes'], dados['contatos']
    # Posição da cidade no estado e parcela do estado: a estatística que só
    # esta página tem (junto com contatos, porte, bairro e novas)
    no_estado = [c for c in agg['por_cnae'][cnae_slug]['cidades'] if c['uf'] == uf]
    posicao = next((i + 1 for i, c in enumerate(no_estado) if c['mun_slug'] == mun_slug), None)
    resumo = _primeira_busca.resumo_publico(
        n, stats['com_contato'], stats['novas_5anos'], stats['porte_top'], stats['bairro_top'],
        posicao, len(no_estado), sum(c['n'] for c in no_estado))

    vizinhos = [c for c in agg['por_cnae'][cnae_slug]['cidades']
                if c['mun_slug'] != mun_slug and c['uf'] == uf][:2]
    if len(vizinhos) < 2:
        vizinhos = [c for c in agg['por_cnae'][cnae_slug]['cidades']
                    if c['mun_slug'] != mun_slug][:2]
    texto = _pseo_texto(seg, combo, stats, vizinhos)

    # Links cruzados: 10 cidades do mesmo CNAE + 10 CNAEs da mesma cidade
    links_cidades = [c for c in agg['por_cnae'][cnae_slug]['cidades']
                     if c['mun_slug'] != mun_slug
                     and c['n'] >= PSEO_MIN_EMPRESAS][:10]
    links_cnaes = []
    for c in agg['por_cidade'].get(mun_slug, []):
        if c['cnae_slug'] != cnae_slug and c['n'] >= PSEO_MIN_EMPRESAS:
            links_cnaes.append({**c, 'seg': CNAE_POR_SLUG[c['cnae_slug']]})
    links_cnaes = links_cnaes[:10]

    seg_min = _seg_minusculo(seg)
    botao = _primeira_busca.texto_botao(contatos)
    # FAQ com números reais e a resposta de quem quer vender
    cnae_fmt = cnae_formatado(seg['codigo'])
    faq = [
        (f"Quantas empresas de {seg['nome']} existem em {mun}?",
         f"Segundo os dados abertos do CNPJ da Receita Federal, {mun} - {uf} "
         f"tem {n} empresas ativas de {seg['nome']} (CNAE {cnae_fmt}). "
         f"Dessas, {stats['novas_5anos']} abriram nos últimos 5 anos e "
         f"{stats['com_contato']} têm telefone ou e-mail no cadastro público."),
        (f"Como baixar a lista de {seg_min} em {mun} com telefone e e-mail?",
         (f"Crie a conta grátis do TurboVenda por esta página: assim que ela é criada, "
          f"{'os ' + str(contatos) + ' primeiros contatos' if contatos > 1 else 'o primeiro contato'} "
          f"com telefone ou e-mail ficam no seu painel, prontos para baixar em planilha, "
          f"e o robô segue buscando site, telefone e o sócio das demais. "
          if contatos else
          f"Crie a conta grátis do TurboVenda por esta página: o robô começa a buscar "
          f"site, telefone, e-mail e o sócio destas {n} empresas assim que a conta é criada. ")
         + "Esta página mostra só nomes e contagens: telefone e e-mail não são publicados."),
        ("De onde vêm esses dados?",
         "Dos dados abertos do CNPJ publicados pela Receita Federal. O TurboVenda "
         "conta as empresas ativas de cada CNAE por cidade e não publica telefone, "
         "e-mail nem dados de sócios. Pedidos de remoção ou correção são atendidos "
         "pela página Sobre os dados."),
    ]

    # Indexação: só tier >= 15 dentro do rollout gate
    indexavel = (n >= PSEO_MIN_INDEX and (cnae_slug, mun_slug) in agg['sitemap_set'])
    robots_meta = 'index, follow' if indexavel else 'noindex, follow'

    # JSON-LD (montado em Python -> sempre parseável)
    ld_breadcrumb = json.dumps({
        "@context": "https://schema.org", "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home",
             "item": f"{_PSEO_BASE}/"},
            {"@type": "ListItem", "position": 2, "name": "Empresas",
             "item": f"{_PSEO_BASE}/empresas"},
            {"@type": "ListItem", "position": 3, "name": seg['label'],
             "item": f"{_PSEO_BASE}/empresas/{cnae_slug}"},
            {"@type": "ListItem", "position": 4,
             "name": f"{mun} - {uf}", "item": canonical},
        ]}, ensure_ascii=False)
    ld_itemlist = json.dumps({
        "@context": "https://schema.org", "@type": "ItemList",
        "name": f"Lista de {seg_min} em {mun} - {uf}",
        "numberOfItems": n,
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1,
             "item": {"@type": "Organization", "name": nome_emp,
                      "address": {"@type": "PostalAddress",
                                  "addressLocality": mun,
                                  "addressRegion": uf,
                                  "addressCountry": "BR"}}}
            for i, nome_emp in enumerate(nomes[:10])
        ]}, ensure_ascii=False)
    ld_faq = json.dumps({
        "@context": "https://schema.org", "@type": "FAQPage",
        "mainEntity": [
            {"@type": "Question", "name": q,
             "acceptedAnswer": {"@type": "Answer", "text": a}}
            for q, a in faq
        ]}, ensure_ascii=False)

    # Título, H1 e descrição na intenção de quem vende (Search Console:
    # quem chegava procurava UMA empresa e não virava cadastro)
    rotulo = seg.get('label') or seg['nome'].capitalize()
    titulo = _cabe([f"Lista de {seg_min} em {mun} - {uf} para prospecção",
                    f"Lista de {seg_min} em {mun}/{uf} para prospecção",
                    f"Lista de {seg_min} em {mun} para prospecção",
                    f"Lista de {seg_min} em {mun} - {uf}",
                    f"{rotulo} em {mun} - {uf}: lista",
                    f"{rotulo} em {mun} - {uf}",
                    f"{rotulo} em {mun}"])
    h1 = f"Lista de {seg_min} em {mun} - {uf} para prospecção"
    extra = (f"{_fmt_n(stats['com_contato'])} com telefone ou e-mail. "
             if stats['com_contato'] else '')
    oferta_txt = (f"{botao} para prospectar." if contatos
                  else "Prospecte grátis com o TurboVenda.")
    descricao = _cabe([f"{_fmt_n(n)} {seg_min} ativas em {mun} - {uf} na Receita Federal. "
                       f"{extra}{oferta_txt}",
                       f"{_fmt_n(n)} {seg_min} ativas em {mun} - {uf}. {extra}{oferta_txt}",
                       f"{_fmt_n(n)} {seg_min} ativas em {mun} - {uf}. {oferta_txt}",
                       f"Lista de {seg_min} em {mun} - {uf} para prospecção: "
                       f"{_fmt_n(n)} empresas ativas."], DESCRICAO_MAX)
    cta_url = (f"/cadastro?utm_source=pseo&utm_medium=organic"
               f"&utm_campaign={cnae_slug}-{mun_slug}"
               f"&alvo={cnae_slug}&cidade={mun_slug}")

    return render_template('empresas_cidade.html', seg=seg, combo=combo,
                           n=n, municipio=mun, uf=uf, seg_min=seg_min,
                           uf_nome=UF_NOMES.get(uf, uf), nomes=nomes,
                           resumo=resumo, contatos=contatos, botao=botao,
                           limite_entrega=_primeira_busca.LIMITE_ENTREGA,
                           texto=texto, h1=h1, n_fmt=_fmt_n(n),
                           faq=faq, links_cidades=links_cidades,
                           links_cnaes=links_cnaes, cnae_fmt=cnae_fmt,
                           robots_meta=robots_meta, canonical=canonical,
                           ld_breadcrumb=ld_breadcrumb,
                           ld_itemlist=ld_itemlist, ld_faq=ld_faq,
                           titulo=titulo, descricao=descricao,
                           cta_url=cta_url, ga_id=GA_MEASUREMENT_ID)


PSEO_ESTADO_MIN = 20        # página de estado só com >= 20 empresas
PSEO_ESTADO_INDEX = 30      # e indexável a partir de 30
PSEO_CIDADE_HUB_INDEX = 3   # hub da cidade indexável com >= 3 segmentos com página


def _fmt_n(n):
    """6739551 -> '6.739.551'."""
    return f'{n:,}'.replace(',', '.')


def _pct(parte, todo):
    return f"{(100 * parte / todo):.1f}".replace('.', ',') if todo else '0'


def _pseo_estados_do_cnae(agg, cnae_slug):
    """[{uf, uf_nome, total, cidades}] do segmento, maior estado primeiro."""
    por_uf = {}
    for c in agg['por_cnae'].get(cnae_slug, {}).get('cidades', []):
        d = por_uf.setdefault(c['uf'], {'uf': c['uf'],
                                        'uf_nome': UF_NOMES.get(c['uf'], c['uf']),
                                        'total': 0, 'cidades': []})
        d['total'] += c['n']
        d['cidades'].append(c)
    return sorted(por_uf.values(), key=lambda d: -d['total'])


def _pseo_estado_ok(d):
    return d['total'] >= PSEO_ESTADO_MIN and len(d['cidades']) >= 2


def _pseo_cidade_hub_info(agg, mun_slug):
    combos = agg['por_cidade'].get(mun_slug) or []
    com_pagina = [c for c in combos if c['n'] >= PSEO_MIN_EMPRESAS]
    return combos, com_pagina


def _ld(obj):
    return json.dumps(obj, ensure_ascii=False)


def _ld_breadcrumb(itens):
    return _ld({"@context": "https://schema.org", "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": i + 1, "name": nome,
                     "item": url} for i, (nome, url) in enumerate(itens)]})


def _ld_faq(faq):
    return _ld({"@context": "https://schema.org", "@type": "FAQPage",
                "mainEntity": [{"@type": "Question", "name": q,
                                "acceptedAnswer": {"@type": "Answer", "text": a}}
                               for q, a in faq]})


@app.route('/empresas/<cnae_slug>/estado/<uf>')
def pseo_estado(cnae_slug, uf):
    """Segmento num estado: ranking real das cidades do UF."""
    if uf != uf.lower():
        return redirect(f'/empresas/{cnae_slug}/estado/{uf.lower()}', 301)
    UF = uf.upper()
    seg = CNAE_POR_SLUG.get(cnae_slug)
    if not seg or UF not in UF_NOMES:
        return _pseo_404()
    agg = _pseo_agg()
    estados = _pseo_estados_do_cnae(agg, cnae_slug)
    d = next((e for e in estados if e['uf'] == UF), None)
    if not d or not _pseo_estado_ok(d):
        return _pseo_404()
    uf_nome = UF_NOMES[UF]
    n, cidades = d['total'], d['cidades']
    total_br = agg['por_cnae'][cnae_slug]['total']
    rank = estados.index(d) + 1
    top3 = cidades[:3]
    n_top3 = sum(c['n'] for c in top3)
    com_pagina = [c for c in cidades if c['n'] >= PSEO_MIN_EMPRESAS]
    nome, label = seg['nome'], seg['label']
    cnae_fmt = cnae_formatado(seg['codigo'])

    texto = [
        f"{no_uf(UF)[0].upper() + no_uf(UF)[1:]} há {_fmt_n(n)} empresas ativas de {nome} (CNAE {cnae_fmt}), "
        f"espalhadas por {len(cidades)} municípios, segundo os dados abertos do CNPJ "
        f"da Receita Federal. É o {rank}º estado do país nesse segmento, com "
        f"{_pct(n, total_br)}% das {_fmt_n(total_br)} empresas ativas do Brasil.",
        "A maior concentração está em " + ', '.join(
            f"{c['municipio']} ({_fmt_n(c['n'])})" for c in top3)
        + f": juntas, essas cidades somam {_pct(n_top3, n)}% do segmento no estado. "
        f"{len(com_pagina)} municípios têm 8 ou mais empresas e ganharam página "
        f"própria com a lista completa (razão social, bairro, porte e ano de abertura).",
        f"Para prospectar {label.lower()} {no_uf(UF)}, comece pelas cidades do topo "
        f"do ranking — mais empresas por visita e por campanha — e amplie o raio para "
        f"as vizinhas quando a lista esgotar. O TurboVenda transforma esses CNPJs em "
        f"leads com telefone, e-mail e site encontrados em fontes públicas.",
    ]
    faq = [
        (f"Quantas empresas de {nome} existem {no_uf(UF)}?",
         f"Segundo os dados abertos do CNPJ da Receita Federal, são {_fmt_n(n)} "
         f"empresas ativas de {nome} (CNAE {cnae_fmt}) em {len(cidades)} municípios "
         f"{do_uf(UF)}."),
        (f"Qual cidade {do_uf(UF)} tem mais empresas de {nome}?",
         f"{top3[0]['municipio']}, com {_fmt_n(top3[0]['n'])} empresas ativas"
         + (f", seguida de {top3[1]['municipio']} ({_fmt_n(top3[1]['n'])})"
            if len(top3) > 1 else '') + "."),
        ("Como conseguir telefone e e-mail dessas empresas?",
         "Esta página mostra só contagens públicas. No TurboVenda, a IA enriquece "
         "cada empresa com telefone, e-mail e site de fontes públicas e escreve a "
         "primeira abordagem. O plano grátis inclui 50 leads, sem cartão."),
    ]
    outros_estados = [e for e in estados if e['uf'] != UF and _pseo_estado_ok(e)][:12]
    outros_segmentos = []
    for s in CNAE_B2B:
        if s['slug'] == cnae_slug:
            continue
        e = next((x for x in _pseo_estados_do_cnae(agg, s['slug'])
                  if x['uf'] == UF), None)
        if e and _pseo_estado_ok(e):
            outros_segmentos.append({'seg': s, 'total': e['total']})
    outros_segmentos.sort(key=lambda x: -x['total'])

    canonical = f'{_PSEO_BASE}/empresas/{cnae_slug}/estado/{uf}'
    indexavel = n >= PSEO_ESTADO_INDEX
    return render_template(
        'empresas_estado.html', seg=seg, uf=UF, uf_slug=uf, uf_nome=uf_nome,
        n=n, cidades=cidades, texto=texto, faq=faq, cnae_fmt=cnae_fmt,
        destaques=[(_fmt_n(n), 'empresas ativas'),
                   (str(len(cidades)), 'municípios'),
                   (f'{rank}º', 'estado do país'),
                   (f'{_pct(n, total_br)}%', 'do total nacional')],
        outros_estados=outros_estados, outros_segmentos=outros_segmentos[:12],
        pseo_min=PSEO_MIN_EMPRESAS,
        titulo=_cabe([f"{label} {no_uf(UF)}: {_fmt_n(n)} empresas ativas | TurboVenda",
                      f"{label} {no_uf(UF)}: {_fmt_n(n)} empresas | TurboVenda",
                      f"{label} {no_uf(UF)}: {_fmt_n(n)} empresas",
                      f"{label} {no_uf(UF)}"]),
        descricao=_cabe([f"{_fmt_n(n)} empresas ativas de {nome} {no_uf(UF)}, em "
                         f"{len(cidades)} cidades. Ranking por município com dados "
                         f"abertos do CNPJ. Prospecte com IA grátis.",
                         f"{_fmt_n(n)} empresas ativas de {nome} {no_uf(UF)}, em "
                         f"{len(cidades)} cidades, com ranking por município.",
                         f"{_fmt_n(n)} empresas ativas de {nome} {no_uf(UF)}."],
                        DESCRICAO_MAX),
        canonical=canonical,
        robots_meta='index, follow' if indexavel else 'noindex, follow',
        ld_json=[_ld_breadcrumb([
            ("Home", f"{_PSEO_BASE}/"), ("Empresas", f"{_PSEO_BASE}/empresas"),
            (label, f"{_PSEO_BASE}/empresas/{cnae_slug}"), (uf_nome, canonical)]),
            _ld_faq(faq)],
        cta_url=(f"/cadastro?utm_source=pseo&utm_medium=organic"
                 f"&utm_campaign={cnae_slug}-{uf}"),
        ga_id=GA_MEASUREMENT_ID)


@app.route('/empresas/cidade/<mun_slug>')
def pseo_cidade_hub(mun_slug):
    """Todas as atividades B2B de uma cidade, com o total real de CNPJs."""
    agg = _pseo_agg()
    combos, com_pagina = _pseo_cidade_hub_info(agg, mun_slug)
    if not com_pagina:
        return _pseo_404()
    mun, UF = combos[0]['municipio'], combos[0]['uf']
    uf_nome = UF_NOMES.get(UF, UF)
    total = agg['total_cidade'].get(mun_slug)
    ranking = agg['ranking_uf'].get(UF, [])
    rank = ranking.index(mun_slug) + 1 if mun_slug in ranking else None
    b2b = sum(c['n'] for c in combos)
    segs = [{**c, 'seg': CNAE_POR_SLUG[c['cnae_slug']],
             'tem_pagina': c['n'] >= PSEO_MIN_EMPRESAS} for c in combos]
    top3 = segs[:3]

    texto = []
    if total and rank:
        texto.append(
            f"{mun} - {UF} tem {_fmt_n(total)} CNPJs ativos somando todas as "
            f"atividades, segundo os dados abertos da Receita Federal — é a "
            f"{rank}ª cidade {do_uf(UF)} em número de empresas, entre "
            f"{len(ranking)} municípios.")
    texto.append(
        f"Nos segmentos B2B mapeados pelo TurboVenda, a cidade soma {_fmt_n(b2b)} "
        f"empresas em {len(segs)} atividades. As maiores são "
        + ', '.join(f"{s['seg']['label'].lower()} ({_fmt_n(s['n'])})" for s in top3)
        + f". {len(com_pagina)} segmentos têm 8 ou mais empresas e ganharam página "
        f"com a lista completa — razão social, bairro, porte e ano de abertura.")
    texto.append(
        f"Use a tabela abaixo para escolher por onde começar a prospecção em {mun}: "
        f"segmentos grandes rendem volume; os menores costumam ter menos "
        f"concorrência batendo na mesma porta.")
    faq = [
        (f"Quantas empresas existem em {mun}?",
         (f"Segundo os dados abertos do CNPJ, {mun} - {UF} tem {_fmt_n(total)} "
          f"empresas ativas em todas as atividades." if total else
          f"Nos segmentos B2B mapeados, {mun} - {UF} tem {_fmt_n(b2b)} empresas "
          f"ativas.")),
        (f"Quais segmentos B2B têm mais empresas em {mun}?",
         "Pelos dados da Receita Federal: " + '; '.join(
             f"{s['seg']['label']} ({_fmt_n(s['n'])})" for s in top3) + "."),
        (f"Como conseguir uma lista de empresas de {mun} com telefone?",
         "As páginas de cada segmento trazem a lista com dados cadastrais públicos. "
         "Para telefone, e-mail e site, o TurboVenda enriquece cada empresa com "
         "fontes públicas — o plano grátis inclui 50 leads, sem cartão."),
    ]
    vizinhas = []
    if rank:
        janela = ranking[max(0, rank - 7):rank + 6]
        for ms in janela:
            if ms == mun_slug:
                continue
            cb, cp = _pseo_cidade_hub_info(agg, ms)
            if len(cp) >= PSEO_CIDADE_HUB_INDEX:
                vizinhas.append({'mun_slug': ms, 'municipio': cb[0]['municipio'],
                                 'uf': UF, 'total': agg['total_cidade'][ms]})
    canonical = f'{_PSEO_BASE}/empresas/cidade/{mun_slug}'
    destaques = [(_fmt_n(b2b), 'empresas em segmentos B2B'),
                 (str(len(segs)), 'segmentos B2B presentes')]
    if total:
        destaques.insert(0, (_fmt_n(total), 'CNPJs ativos (todas as atividades)'))
    if rank:
        destaques.append((f'{rank}ª', f'cidade do {UF} em empresas'))
    return render_template(
        'empresas_cidade_hub.html', municipio=mun, uf=UF, uf_nome=uf_nome,
        mun_slug=mun_slug, segs=segs, texto=texto, faq=faq, destaques=destaques,
        vizinhas=vizinhas[:10],
        titulo=_cabe([f"Empresas em {mun} - {UF}: "
                      + (f"{_fmt_n(total)} CNPJs ativos" if total else
                         f"{_fmt_n(b2b)} empresas B2B") + " | TurboVenda",
                      f"Empresas em {mun} - {UF}: "
                      + (f"{_fmt_n(total)} CNPJs ativos" if total else
                         f"{_fmt_n(b2b)} empresas B2B"),
                      f"Empresas em {mun} - {UF}"]),
        descricao=_cabe([f"Lista de empresas em {mun} - {UF} por segmento: "
                         f"{_fmt_n(b2b)} empresas B2B em {len(segs)} atividades, com "
                         f"dados abertos do CNPJ. Veja a lista e prospecte com IA.",
                         f"Lista de empresas em {mun} - {UF}: {_fmt_n(b2b)} empresas "
                         f"B2B em {len(segs)} atividades, com dados abertos do CNPJ."],
                        DESCRICAO_MAX),
        canonical=canonical,
        robots_meta=('index, follow' if len(com_pagina) >= PSEO_CIDADE_HUB_INDEX
                     else 'noindex, follow'),
        ld_json=[_ld_breadcrumb([
            ("Home", f"{_PSEO_BASE}/"), ("Empresas", f"{_PSEO_BASE}/empresas"),
            (f"{mun} - {UF}", canonical)]), _ld_faq(faq)],
        cta_url=(f"/cadastro?utm_source=pseo&utm_medium=organic"
                 f"&utm_campaign=cidade-{mun_slug}"),
        ga_id=GA_MEASUREMENT_ID)


# =============================================================================
# Ferramentas gratuitas (sem login) — porta de entrada de tráfego
# =============================================================================

def _ip_cliente():
    """IP do visitante para limite de uso. Atrás do Railway + nginx o
    remote_addr é o do proxy (todos os visitantes dividiriam o mesmo
    limite); o IP real é o penúltimo do X-Forwarded-For — o último é o
    do proxy do Railway, e os primeiros o próprio cliente pode forjar."""
    xff = [p.strip() for p in request.headers.get('X-Forwarded-For', '').split(',')
           if p.strip()]
    return xff[-2] if len(xff) >= 2 else (request.remote_addr or 'local')


FERRAMENTAS = [
    {'slug': 'lista-de-empresas', 'nome': 'Lista de empresas por cidade e segmento',
     'resumo': 'Quantas empresas de um segmento existem numa cidade ou estado, o porte, '
               'a idade, os bairros e 10 nomes de exemplo — direto da base da Receita.'},
    {'slug': 'gerador-de-mensagem-de-prospeccao', 'nome': 'Gerador de mensagem de prospecção',
     'resumo': 'Descreva o que você vende e para quem: a IA escreve a primeira mensagem '
               'de WhatsApp ou e-mail para abordar o cliente.'},
    {'slug': 'calculadora-de-leads', 'nome': 'Calculadora de leads para bater a meta',
     'resumo': 'Da meta de faturamento até quantos leads e contatos por dia você precisa, '
               'com as suas próprias taxas de conversão.'},
]


def _ld_ferramenta(nome, url, desc):
    return _ld({"@context": "https://schema.org", "@type": "WebApplication",
                "name": nome, "url": url, "description": desc,
                "applicationCategory": "BusinessApplication",
                "operatingSystem": "Web", "inLanguage": "pt-BR",
                "offers": {"@type": "Offer", "price": "0", "priceCurrency": "BRL"},
                "publisher": {"@type": "Organization", "name": "TurboVenda",
                              "url": f"{_PSEO_BASE}/"}})


@app.route('/ferramentas')
def ferramentas_hub():
    canonical = f'{_PSEO_BASE}/ferramentas'
    import iscas as _iscas
    novas = [{'slug': _iscas.ISCAS[k]['slug'], 'nome': _iscas.ISCAS[k]['nome'],
              'resumo': _iscas.ISCAS[k]['descricao']} for k in _iscas.NOVAS]
    return render_template(
        'ferramentas_hub.html', ferramentas=FERRAMENTAS + novas,
        titulo='Ferramentas grátis de prospecção B2B | TurboVenda',
        descricao=('13 ferramentas grátis, sem login: lista de empresas e consulta CNAE com dados da '
                   'Receita, diagnóstico de prospecção, ICP, cadência, CAC e LGPD.'),
        canonical=canonical,
        ld_json=[_ld_breadcrumb([("Home", f"{_PSEO_BASE}/"),
                                 ("Ferramentas", canonical)])],
        ga_id=GA_MEASUREMENT_ID)


def _lista_perfil(where, params):
    """Perfil real do recorte (só contagens) a partir de empresas_publicas."""
    hoje = _dt.date.today()
    cortes = [(hoje - _dt.timedelta(days=d)).isoformat() for d in (365, 1826, 3652)]
    r = _pseo_query(
        "SELECT COUNT(*) AS n, "
        "COUNT(*) FILTER (WHERE COALESCE(telefone, '') <> '') AS tel, "
        "COUNT(*) FILTER (WHERE COALESCE(email, '') <> '') AS email, "
        "COUNT(*) FILTER (WHERE porte = '01') AS me, "
        "COUNT(*) FILTER (WHERE porte = '03') AS epp, "
        "COUNT(*) FILTER (WHERE porte = '05') AS demais, "
        "COUNT(*) FILTER (WHERE data_abertura >= %s) AS a1, "
        "COUNT(*) FILTER (WHERE data_abertura >= %s) AS a5, "
        "COUNT(*) FILTER (WHERE data_abertura < %s) AS a10 "
        f"FROM empresas_publicas WHERE situacao = '02' AND {where}",
        tuple(cortes) + tuple(params))
    return {k: int(v or 0) for k, v in r[0].items()} if r else None


def _lista_resultado(agg, seg, UF, cidade):
    codigo = seg['codigo']
    res = {'seg': seg, 'uf': UF, 'uf_nome': UF_NOMES[UF]}
    if cidade:
        alvo = slugify(f'{cidade}-{UF}')
        combo = agg['combos'].get((seg['slug'], alvo))
        if not combo:
            parcial = slugify(cidade)
            res['sugestoes'] = [
                c for c in agg['por_cnae'].get(seg['slug'], {}).get('cidades', [])
                if c['uf'] == UF and c['mun_slug'].startswith(parcial)][:8]
            res['vazio'] = f'{cidade} - {UF}'
            return res
        where = 'cnae_principal = %s AND uf = %s AND municipio = %s'
        params = (codigo, UF, combo['municipio_db'])
        res.update(escopo=f"{combo['municipio']} - {UF}", n=combo['n'],
                   pagina=(f"/empresas/{seg['slug']}/{combo['mun_slug']}"
                           if combo['n'] >= PSEO_MIN_EMPRESAS else None))
        res['bairros'] = _pseo_query(
            "SELECT bairro, COUNT(*) AS n FROM empresas_publicas "
            f"WHERE situacao = '02' AND {where} AND COALESCE(bairro, '') <> '' "
            "GROUP BY bairro ORDER BY n DESC LIMIT 5", params)
    else:
        est = next((e for e in _pseo_estados_do_cnae(agg, seg['slug'])
                    if e['uf'] == UF), None)
        if not est:
            res['vazio'] = UF_NOMES[UF]
            return res
        where = 'cnae_principal = %s AND uf = %s'
        params = (codigo, UF)
        res.update(escopo=UF_NOMES[UF], n=est['total'],
                   top_cidades=est['cidades'][:10],
                   pagina=(f"/empresas/{seg['slug']}/estado/{UF.lower()}"
                           if _pseo_estado_ok(est) else None))
    res['perfil'] = _lista_perfil(where, params)
    # Nomes só onde a página pública do recorte já os mostraria (>= 8)
    if res['n'] >= PSEO_MIN_EMPRESAS:
        res['amostra'] = _pseo_query(
            "SELECT razao_social, nome_fantasia, bairro, municipio, data_abertura "
            f"FROM empresas_publicas WHERE situacao = '02' AND {where} "
            "ORDER BY data_abertura DESC NULLS LAST LIMIT 10", params)
        for e in res['amostra']:
            d = str(e['data_abertura'] or '')
            e['abertura'] = f'{d[5:7]}/{d[:4]}' if len(d) >= 7 else '—'
    return res


@app.route('/ferramentas/lista-de-empresas')
@limiter.limit("40 per hour", key_func=_ip_cliente,
               exempt_when=lambda: not request.args.get('segmento'))
def ferramenta_lista():
    agg = _pseo_agg()
    seg_slug = request.args.get('segmento', '').strip()
    UF = request.args.get('uf', '').strip().upper()
    cidade = request.args.get('cidade', '').strip()[:60]
    resultado, erro = None, None
    if seg_slug:
        seg = CNAE_POR_SLUG.get(seg_slug)
        if not seg:
            erro = 'Escolha um segmento da lista.'
        elif UF not in UF_NOMES:
            erro = 'Escolha o estado.'
        else:
            resultado = _lista_resultado(agg, seg, UF, cidade)
    canonical = f'{_PSEO_BASE}/ferramentas/lista-de-empresas'
    faq = [
        ("De onde vêm os dados?",
         "Dos dados abertos do CNPJ publicados pela Receita Federal: "
         f"{_fmt_n(sum(agg['total_cidade'].values())) if agg['total_cidade'] else '6,7 milhões de'} "
         "empresas ativas. A ferramenta mostra contagens e dados cadastrais públicos."),
        ("A ferramenta é grátis mesmo?",
         "Sim, sem login e sem cartão. Para receber a lista completa com telefone, "
         "e-mail e site, e mensagens de abordagem escritas por IA, use o TurboVenda — "
         "o plano grátis inclui 50 leads."),
        ("Quais segmentos estão disponíveis?",
         f"{len(CNAE_B2B)} segmentos B2B (indústria, atacado, transporte, TI, saúde, "
         "construção e serviços), identificados pelo CNAE principal da empresa."),
    ]
    return render_template(
        'ferramenta_lista.html', segmentos=sorted(CNAE_B2B, key=lambda s: s['label']),
        ufs=sorted(UF_NOMES.items(), key=lambda kv: kv[1]),
        sel={'segmento': seg_slug, 'uf': UF, 'cidade': cidade},
        resultado=resultado, erro=erro, faq=faq, pct=_pct, fmt=_fmt_n,
        porte_labels=PORTE_LABELS,
        titulo='Lista de empresas por cidade e segmento (grátis) | TurboVenda',
        descricao=('Consulte grátis quantas empresas de um segmento existem em uma '
                   'cidade ou estado, com porte, idade, bairros e exemplos. Dados '
                   'abertos do CNPJ da Receita Federal.'),
        canonical=canonical,
        robots_meta='noindex, follow' if request.args else 'index, follow',
        ld_json=[_ld_ferramenta('Lista de empresas por cidade e segmento', canonical,
                                'Consulta gratuita de empresas por CNAE, cidade e '
                                'estado com dados abertos do CNPJ.'),
                 _ld_breadcrumb([("Home", f"{_PSEO_BASE}/"),
                                 ("Ferramentas", f"{_PSEO_BASE}/ferramentas"),
                                 ("Lista de empresas", canonical)]),
                 _ld_faq(faq)],
        ga_id=GA_MEASUREMENT_ID)


# Teto diário de chamadas à IA vindas da ferramenta pública (custo); acima
# dele, e sem chave da Anthropic, entra o modelo pronto
_GERADOR_LIMITE_DIA = int(os.environ.get('GERADOR_LIMITE_DIA', '300'))
_gerador_uso = {'dia': None, 'n': 0}
_gerador_lock = threading.Lock()


def _gerador_pode_usar_ia():
    hoje = _dt.date.today()
    with _gerador_lock:
        if _gerador_uso['dia'] != hoje:
            _gerador_uso.update(dia=hoje, n=0)
        if _gerador_uso['n'] >= _GERADOR_LIMITE_DIA:
            return False
        _gerador_uso['n'] += 1
        return True


def _gerador_modelo_pronto(f):
    dif = f" — {f['diferencial']}" if f['diferencial'] else ''
    if f['canal'] == 'email':
        return {
            'assunto': f"{f['produto'][:60]} para {f['cliente'][:50]}",
            'mensagem': (
                f"Olá, [Nome], tudo bem?\n\n"
                f"Sou [Seu nome], da [Sua empresa]. Trabalhamos com {f['produto']} "
                f"para {f['cliente']}{dif}.\n\n"
                f"Antes de qualquer proposta, queria entender como a [Empresa] resolve "
                f"isso hoje. Você teria 15 minutos nesta semana?\n\n"
                f"Se não for com você, pode me indicar quem cuida disso?\n\n"
                f"Abraço,\n[Seu nome]\n\n"
                f"Se preferir não receber mais mensagens, é só responder \"sair\"."),
        }
    return {
        'assunto': '',
        'mensagem': (
            f"Olá, [Nome]! Aqui é [Seu nome], da [Sua empresa]. "
            f"Trabalhamos com {f['produto']} para {f['cliente']}{dif}. "
            f"Faz sentido eu te mostrar em 10 minutos como funciona para a [Empresa]? "
            f"Se não for com você, me indica quem cuida disso?"),
    }


def _gerador_mensagem(f):
    """(resultado, fonte): fonte 'ia' ou 'modelo'."""
    if _AI_KEY and _gerador_pode_usar_ia():
        canal = 'WhatsApp' if f['canal'] == 'whatsapp' else 'e-mail'
        limite = ('no máximo 420 caracteres, sem assunto' if f['canal'] == 'whatsapp'
                  else 'de 80 a 130 palavras, com assunto de até 60 caracteres')
        prompt = (
            f"Escreva a PRIMEIRA mensagem de prospecção B2B por {canal}.\n"
            f"Quem vende: {f['produto']}\n"
            f"Para quem (cliente ideal): {f['cliente']}\n"
            f"Diferencial informado: {f['diferencial'] or '(nenhum)'}\n\n"
            f"{_REGRAS_COPY}\n"
            "- Use os marcadores [Nome], [Empresa], [Seu nome] e [Sua empresa].\n"
            "- Abra pelo contexto do cliente, não pelo produto. Termine com UMA "
            "pergunta simples (conversa de 10-15 min ou indicação de quem decide).\n"
            "- Nada de números, clientes ou resultados que não foram informados.\n"
            f"- Tamanho: {limite}.\n"
            + ("- Inclua no fim uma linha de opt-out (ex.: responder \"sair\").\n"
               if f['canal'] == 'email' else '')
            + 'Responda só com JSON: {"assunto": "...", "mensagem": "..."}')
        r = _ai_json(prompt, max_tokens=600, modelos=[_AI_FALLBACK])
        if r and str(r.get('mensagem', '')).strip():
            return ({'assunto': str(r.get('assunto', '')).strip()
                     if f['canal'] == 'email' else '',
                     'mensagem': str(r['mensagem']).strip()}, 'ia')
    return _gerador_modelo_pronto(f), 'modelo'


@app.route('/ferramentas/gerador-de-mensagem-de-prospeccao', methods=['GET', 'POST'])
@limiter.limit("8 per hour;25 per day", key_func=_ip_cliente, methods=['POST'])
def ferramenta_gerador():
    campos = ('produto', 'cliente', 'diferencial', 'canal')
    form = {k: '' for k in campos}
    form['canal'] = 'whatsapp'
    resultado, fonte, erro = None, None, None
    if request.method == 'POST':
        form = {k: (request.form.get(k) or '').strip()[:240] for k in campos}
        if form['canal'] not in ('whatsapp', 'email'):
            form['canal'] = 'whatsapp'
        if len(form['produto']) < 3 or len(form['cliente']) < 3:
            erro = 'Conte o que você vende e para quem — duas ou três palavras já bastam.'
        else:
            resultado, fonte = _gerador_mensagem(form)
    canonical = f'{_PSEO_BASE}/ferramentas/gerador-de-mensagem-de-prospeccao'
    faq = [
        ("A mensagem é escrita por IA?",
         "Sim, pelo Claude, da Anthropic — o mesmo modelo que o TurboVenda usa para "
         "escrever as abordagens dos clientes. Se a IA estiver indisponível, você "
         "recebe um modelo pronto montado com as suas respostas."),
        ("Posso usar a mensagem no WhatsApp da empresa?",
         "Pode. Troque os marcadores [Nome] e [Empresa] e personalize com algo "
         "específico de cada cliente — mensagem idêntica para a lista toda vira spam."),
        ("Como mandar para muitas empresas sem fazer tudo à mão?",
         "No TurboVenda a IA escreve uma mensagem diferente para cada lead, a partir "
         "do que encontrou sobre a empresa, e organiza as respostas num CRM. O plano "
         "grátis inclui 50 leads."),
    ]
    return render_template(
        'ferramenta_gerador.html', form=form, resultado=resultado, fonte=fonte,
        erro=erro, faq=faq,
        titulo='Gerador de mensagem de prospecção com IA (grátis) | TurboVenda',
        descricao=('Gere grátis a primeira mensagem de prospecção B2B para WhatsApp ou '
                   'e-mail: diga o que vende e para quem, e a IA escreve a abordagem.'),
        canonical=canonical,
        robots_meta='noindex, follow' if request.method == 'POST' else 'index, follow',
        ld_json=[_ld_ferramenta('Gerador de mensagem de prospecção', canonical,
                                'Gera com IA a primeira mensagem de prospecção B2B '
                                'para WhatsApp ou e-mail.'),
                 _ld_breadcrumb([("Home", f"{_PSEO_BASE}/"),
                                 ("Ferramentas", f"{_PSEO_BASE}/ferramentas"),
                                 ("Gerador de mensagem", canonical)]),
                 _ld_faq(faq)],
        ga_id=GA_MEASUREMENT_ID)


@app.route('/ferramentas/calculadora-de-leads')
def ferramenta_calculadora():
    canonical = f'{_PSEO_BASE}/ferramentas/calculadora-de-leads'
    faq = [
        ("Quais taxas de conversão devo usar?",
         "As do seu próprio funil: conte, nos últimos 3 meses, quantos leads viraram "
         "conversa, quantas conversas viraram reunião, quantas reuniões viraram proposta "
         "e quantas propostas fecharam. Os valores que aparecem preenchidos são só um "
         "exemplo para você trocar."),
        ("E se eu não tiver histórico?",
         "Comece com uma estimativa conservadora, prospecte por 30 dias e refaça a conta "
         "com os números reais. O que importa é medir cada etapa."),
        ("De onde tirar tantos leads?",
         "De uma lista segmentada por CNAE, cidade e porte — a "
         "<a href=\"/ferramentas/lista-de-empresas\">ferramenta de lista de empresas</a> "
         "mostra quantas existem no seu mercado, e o TurboVenda entrega os contatos."),
    ]
    return render_template(
        'ferramenta_calculadora.html', faq=faq,
        titulo='Calculadora de leads: quantos preciso para bater a meta? | TurboVenda',
        descricao=('Calcule grátis quantos leads, conversas, reuniões e propostas por '
                   'mês e por dia você precisa para bater a meta de faturamento.'),
        canonical=canonical,
        ld_json=[_ld_ferramenta('Calculadora de leads', canonical,
                                'Calcula o funil reverso de vendas: da meta de '
                                'faturamento aos leads por dia.'),
                 _ld_breadcrumb([("Home", f"{_PSEO_BASE}/"),
                                 ("Ferramentas", f"{_PSEO_BASE}/ferramentas"),
                                 ("Calculadora de leads", canonical)]),
                 _ld_faq([(q, re.sub(r'<[^>]+>', '', a)) for q, a in faq])],
        ga_id=GA_MEASUREMENT_ID)


# =============================================================================
# Relatório de dados próprios (Fase 4 do growth): números agregados da base
# completa da Receita, calculados no PC (scripts/relatorio_dados.py) e
# gravados na tabela relatorio_dados. Gráficos incorporáveis por iframe.
# =============================================================================

import relatorio_graficos  # noqa: E402

RELATORIO_URL = '/dados/empresas-ativas-no-brasil'
_rel_cache = {'em': 0.0, 'linha': None}
_MESES = ('janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho',
          'agosto', 'setembro', 'outubro', 'novembro', 'dezembro')


def _relatorio_dados():
    if time.time() - _rel_cache['em'] < 3600:
        return _rel_cache['linha']
    linha = None
    if DATABASE_URL:
        try:
            with _conn() as conn:
                c = conn.cursor()
                c.execute("SELECT to_regclass('public.relatorio_dados') AS t")
                if c.fetchone()['t']:
                    c.execute('SELECT gerado_em, base_mes, dados FROM relatorio_dados '
                              'ORDER BY id DESC LIMIT 1')
                    linha = c.fetchone()
        except Exception:
            logger.exception('relatorio_dados: falha ao ler')
    _rel_cache.update(em=time.time(), linha=linha)
    return linha


def _relatorio_contexto(linha, tema):
    d = linha['dados']
    if isinstance(d, str):
        d = json.loads(d)
    mes = linha['base_mes'] or ''
    mes_br = (f"{_MESES[int(mes[5:7]) - 1]} de {mes[:4]}" if len(mes) >= 7 else 'mês mais recente')
    total = d['total']
    pct = lambda n: round(100 * n / total) if total else 0  # noqa: E731
    estados = d['por_uf'][:15]
    anos = [a for a in d['por_ano'] if a['ano'] >= 2010]
    ano_max = max(anos, key=lambda a: a['n']) if anos else None
    segmentos = d['por_segmento'][:15]
    graficos = {
        'estados': {
            'titulo': 'Empresas ativas por estado (15 maiores)',
            'svg': relatorio_graficos.barras([(e['nome'], e['n']) for e in estados],
                                             'Empresas ativas por estado', tema=tema),
            'tabela': [(e['nome'], e['n']) for e in d['por_uf']]},
        'aberturas': {
            'titulo': 'Empresas ativas hoje, por ano de abertura',
            'svg': relatorio_graficos.colunas(
                [(a['ano'], a['n']) for a in anos], 'Empresas ativas por ano de abertura',
                destacar={anos[-1]['ano'], ano_max['ano']} if anos else (), tema=tema),
            'tabela': [(a['ano'], a['n']) for a in anos]},
        'segmentos': {
            'titulo': 'Segmentos B2B com mais empresas ativas',
            'svg': relatorio_graficos.barras([(x['nome'], x['n']) for x in segmentos],
                                             'Segmentos B2B com mais empresas ativas', tema=tema),
            'tabela': [(x['nome'], x['n']) for x in d['por_segmento']]},
        'porte': {
            'titulo': 'Empresas ativas por porte',
            'svg': relatorio_graficos.barras([(x['porte'], x['n']) for x in d['por_porte']],
                                             'Empresas ativas por porte', tema=tema),
            'tabela': [(x['porte'], x['n']) for x in d['por_porte']]},
    }
    agg = _pseo_agg() if DATABASE_URL or _PSEO_SQLITE else {'cidades': {}}
    cidades = []
    for x in d['cidades'][:10]:
        nome = nome_municipio(x['municipio'], x['uf'])
        slug = slugify(f"{x['municipio']}-{x['uf']}")
        cidades.append({'nome': nome, 'uf': x['uf'], 'n': x['n'],
                        'url': f'/empresas/cidade/{slug}' if slug in (agg or {}).get('cidades', {}) else None})
    sp = next((e for e in d['por_uf'] if e['uf'] == 'SP'), None)
    return {
        'd': d, 'mes_br': mes_br, 'gerado_em': linha['gerado_em'], 'fmt': relatorio_graficos.fmt_n,
        'pct_socio': pct(d['com_socio']), 'pct_sp': pct(sp['n']) if sp else 0,
        'abertas_ano_passado': next((a['n'] for a in anos if a['ano'] == _dt.date.today().year - 1), None),
        'ano_passado': _dt.date.today().year - 1,
        'graficos': graficos, 'cidades': cidades, 'segmento_top': segmentos[0] if segmentos else None,
        'citacao': (f'Fonte: TurboVenda, com dados abertos do CNPJ da Receita Federal '
                    f'(base de {mes_br}).'),
    }


@app.route(RELATORIO_URL)
def relatorio_dados_pagina():
    linha = _relatorio_dados()
    if not linha:
        return render_template('404.html'), 404
    ctx = _relatorio_contexto(linha, 'escuro')
    canonical = f'{_SITE}{RELATORIO_URL}'
    total_fmt = ctx['fmt'](ctx['d']['total'])
    ld_dataset = json.dumps({
        '@context': 'https://schema.org', '@type': 'Dataset',
        'name': 'Empresas ativas no Brasil por estado, ano de abertura, segmento e porte',
        'description': (f'Contagem de {total_fmt} empresas ativas com telefone ou e-mail '
                        f'cadastrado, a partir dos dados abertos do CNPJ da Receita Federal '
                        f'(base de {ctx["mes_br"]}).'),
        'url': canonical, 'inLanguage': 'pt-BR', 'spatialCoverage': 'Brasil',
        'creator': {'@id': f'{_SITE}/#organizacao'},
        'isBasedOn': 'https://dados.gov.br/dados/conjuntos-dados/cadastro-nacional-da-pessoa-juridica---cnpj',
        'dateModified': ctx['gerado_em'].date().isoformat(),
    }, ensure_ascii=False)
    return render_template(
        'relatorio_dados.html', **ctx, url=RELATORIO_URL,
        titulo=f'Empresas ativas no Brasil: {total_fmt} pela Receita | TurboVenda',
        descricao=(f'{total_fmt} empresas ativas com contato na Receita Federal, por estado, '
                   f'ano de abertura, segmento e porte. Base de {ctx["mes_br"]}, com gráficos '
                   f'para incorporar.'),
        canonical=canonical,
        ld_json=[ld_dataset, _ld_breadcrumb([('Home', f'{_SITE}/'), ('Empresas', f'{_SITE}/empresas'),
                                             ('Empresas ativas no Brasil', canonical)])],
        ga_id=GA_MEASUREMENT_ID)


import videos as _videos  # noqa: E402


@app.route('/videos')
def videos_hub():
    if not _videos.VIDEOS:
        return render_template('404.html'), 404
    canonical = f'{_SITE}/videos'
    itens = ''.join(f'<li><a href="/videos/{v["slug"]}">{v["titulo"]}</a></li>' for v in _videos.VIDEOS)
    return render_template(
        'video.html', v={'titulo': 'Vídeos sobre prospecção B2B', 'descricao': '',
                         'youtube_id': _videos.VIDEOS[0]['youtube_id'], 'capitulos': [],
                         'transcricao': ''},
        lista=itens, inicio=None, titulo='Vídeos sobre prospecção B2B | TurboVenda',
        descricao='Vídeos curtos e aulas sobre prospecção B2B, listas de empresas e abordagem.',
        canonical=canonical, ld_json=[_ld_breadcrumb([('Home', f'{_SITE}/'), ('Vídeos', canonical)])],
        ga_id=GA_MEASUREMENT_ID)


@app.route('/videos/<slug>')
def video_pagina(slug):
    v = _videos.por_slug(slug)
    if not v:
        return render_template('404.html'), 404
    canonical = f'{_SITE}/videos/{slug}'
    inicio = request.args.get('t', type=int)
    return render_template(
        'video.html', v=v, inicio=inicio, titulo=f"{v['titulo']} | TurboVenda",
        descricao=v['descricao'], canonical=canonical,
        ld_json=[json.dumps(_videos.ld_video(v, _SITE), ensure_ascii=False),
                 _ld_breadcrumb([('Home', f'{_SITE}/'), ('Vídeos', f'{_SITE}/videos'),
                                 (v['titulo'], canonical)])],
        ga_id=GA_MEASUREMENT_ID)


@app.route('/imprensa')
def imprensa():
    linha = _relatorio_dados()
    ctx = _relatorio_contexto(linha, 'escuro') if linha else {'d': None}
    canonical = f'{_SITE}/imprensa'
    return render_template(
        'imprensa.html', **ctx, url=RELATORIO_URL,
        titulo='Kit de imprensa: números, gráficos e marca | TurboVenda',
        descricao=('Números sobre as empresas ativas no Brasil a partir dos dados abertos da '
                   'Receita, gráficos para incorporar, logo e contato do TurboVenda.'),
        canonical=canonical,
        ld_json=[_ld_breadcrumb([('Home', f'{_SITE}/'), ('Imprensa', canonical)])],
        ga_id=GA_MEASUREMENT_ID)


@app.route(f'{RELATORIO_URL}/embed/<grafico>')
def relatorio_dados_embed(grafico):
    linha = _relatorio_dados()
    if not linha:
        return render_template('404.html'), 404
    ctx = _relatorio_contexto(linha, 'claro')
    g = ctx['graficos'].get(grafico)
    if not g:
        return render_template('404.html'), 404
    return render_template('relatorio_embed.html', g=g, citacao=ctx['citacao'],
                           url=f'{_SITE}{RELATORIO_URL}')


# =============================================================================
# Comparativos "alternativa ao X" — fatos públicos com fonte e data
# =============================================================================

from conteudo_alternativas import ALTERNATIVAS  # noqa: E402
_ALT_POR_SLUG = {a['slug']: a for a in ALTERNATIVAS}


@app.route('/alternativas')
def alternativas_hub():
    canonical = f'{_PSEO_BASE}/alternativas'
    return render_template(
        'alternativas_hub.html', alternativas=ALTERNATIVAS,
        titulo='Alternativas a Econodata, Speedio, Leads2b e Apollo | TurboVenda',
        descricao=('Comparativos honestos entre o TurboVenda e as principais '
                   'ferramentas de prospecção B2B: base de dados, CRM, preço e '
                   'quando cada uma faz mais sentido.'),
        canonical=canonical,
        ld_json=[_ld_breadcrumb([("Home", f"{_PSEO_BASE}/"),
                                 ("Alternativas", canonical)])],
        ga_id=GA_MEASUREMENT_ID)


@app.route('/alternativas/<slug>')
def alternativa_page(slug):
    a = _ALT_POR_SLUG.get(slug)
    if not a:
        return render_template('404.html'), 404
    canonical = f'{_PSEO_BASE}/alternativas/{slug}'
    return render_template(
        'alternativa.html', a=a,
        outras=[x for x in ALTERNATIVAS if x['slug'] != slug],
        titulo=a['titulo'], descricao=a['desc'], canonical=canonical,
        ld_json=[_ld_breadcrumb([("Home", f"{_PSEO_BASE}/"),
                                 ("Alternativas", f"{_PSEO_BASE}/alternativas"),
                                 (a['nome'], canonical)]),
                 _ld_faq(a['faq'])],
        ga_id=GA_MEASUREMENT_ID)


@app.route('/favicon.ico')
def favicon():
    # O Google não aceita favicon em data: URI nos resultados de busca e
    # sempre procura /favicon.ico
    return send_file(os.path.join(app.root_path, 'static', 'favicon.ico'),
                     mimetype='image/vnd.microsoft.icon', max_age=7 * 86400)


@app.route('/manifest.json')
def manifest_json():
    m = {
        "name": "TurboVenda",
        "short_name": "TurboVenda",
        "description": "Prospecção B2B automática com IA",
        "start_url": "/dashboard",
        "display": "standalone",
        "background_color": "#060b18",
        "theme_color": "#6366f1",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"}
        ]
    }
    return jsonify(m)


@app.route('/.well-known/security.txt')
def security_txt():
    txt = (
        "Contact: mailto:suporte@turbovenda.com.br\n"
        "Preferred-Languages: pt-BR, en\n"
        "Canonical: https://www.turbovenda.com.br/.well-known/security.txt\n"
        "Expires: 2027-06-01T00:00:00.000Z\n"
    )
    return app.response_class(txt, mimetype='text/plain')


@app.route('/termos')
def termos():
    return render_template('termos.html', ga_id=GA_MEASUREMENT_ID)


@app.route('/privacidade')
def privacidade():
    return render_template('privacidade.html', ga_id=GA_MEASUREMENT_ID)


_DDL_AVALIACOES = ("""CREATE TABLE IF NOT EXISTS public.avaliacoes (
    user_id BIGINT PRIMARY KEY, nota SMALLINT NOT NULL CHECK (nota BETWEEN 1 AND 5),
    texto TEXT, autoriza BOOLEAN NOT NULL DEFAULT FALSE,
    criado_em TIMESTAMP DEFAULT NOW(), atualizado_em TIMESTAMP DEFAULT NOW())""")
_MESES_CURTOS = ('jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez')


def _avaliacoes_publicas(limite=6):
    """Só as reais, enviadas no app, com autorização marcada, nota 4+ e texto.
    Sem nome nem empresa (LGPD): mostra o mês em que a pessoa virou cliente."""
    if not DATABASE_URL:
        return []
    try:
        conn = _conn()
        try:
            c = conn.cursor()
            c.execute("""SELECT a.nota, a.texto, u.criado_em FROM public.avaliacoes a
                         JOIN users u ON u.id = a.user_id AND u.ativo
                         WHERE a.autoriza AND a.nota >= 4 AND length(COALESCE(a.texto, '')) >= 20
                         ORDER BY a.nota DESC, a.atualizado_em DESC LIMIT %s""", (limite,))
            return [{'nota': int(r['nota']), 'texto': r['texto'].strip(),
                     'mes': (f"desde {_MESES_CURTOS[r['criado_em'].month - 1]}/{r['criado_em'].year}"
                             if r['criado_em'] else '')} for r in c.fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


@app.route('/precos')
def precos():
    return render_template('precos.html', ga_id=GA_MEASUREMENT_ID, avaliacoes=_avaliacoes_publicas())


@app.route('/avaliar', methods=['GET', 'POST'])
@login_required
def avaliar():
    """Avaliação dentro do app (nota, frase e autorização para publicar)."""
    uid = session['user_id']
    salvo = False
    erro = ''
    if request.method == 'POST':
        try:
            nota = int(request.form.get('nota') or 0)
        except ValueError:
            nota = 0
        texto = ' '.join((request.form.get('texto') or '').split())[:400]
        autoriza = request.form.get('autoriza') == '1'
        if not 1 <= nota <= 5:
            erro = 'Escolha uma nota de 1 a 5.'
        else:
            conn = _conn()
            try:
                c = conn.cursor()
                c.execute(_DDL_AVALIACOES)
                c.execute("""INSERT INTO public.avaliacoes (user_id, nota, texto, autoriza)
                             VALUES (%s, %s, %s, %s)
                             ON CONFLICT (user_id) DO UPDATE SET nota = EXCLUDED.nota, texto = EXCLUDED.texto,
                                 autoriza = EXCLUDED.autoriza, atualizado_em = NOW()""",
                          (uid, nota, texto or None, autoriza))
                conn.commit()
            finally:
                conn.close()
            _evento('review_submitted', uid, nota=nota, autoriza=autoriza)
            salvo = True
    indicacao = f"{APP_URL}/?indica={_codigo_indicacao(uid)}"
    return render_template('avaliar.html', salvo=salvo, erro=erro, indicacao=indicacao,
                           premio_dias=_oferta.PREMIO_INDICACAO_DIAS)


@app.route('/trial-expirado')
@login_required
def trial_expirado():
    user = get_current_user()
    if not user:
        return redirect(url_for('login'))
    plano = (user.get('plano') or 'trial')
    if plano != 'trial':
        return redirect(url_for('dashboard'))
    expira = user.get('plano_expira')
    if expira:
        from datetime import datetime
        if isinstance(expira, str):
            expira = datetime.fromisoformat(expira)
        if expira >= datetime.now():
            return redirect(url_for('dashboard'))
    # O que a pessoa já tem fica à vista (só nome e cidade dos leads, contato
    # trancado) com o pagamento ali mesmo: Pix na hora ou cartão. Toda página
    # logada de um teste vencido cai aqui (login_required); 'de' diz de onde.
    schema = user.get('schema_name') or f'emp_{user["id"]}'
    rota = re.sub(r'[^a-z0-9_]', '', (request.args.get('de') or '').lower())[:40]
    return _tela_pagar(user, request.args.get('plano', 'starter'),
                       _oferta.token_pagar(app.secret_key, user['id']), 'vencido',
                       expirado=True, amostra=_amostra_leads(schema), rota=rota)


@app.route('/dashboard')
@login_required
def dashboard():
    uid = session.get('user_id')
    schema = f'emp_{uid}'
    user = get_current_user() or {'id': uid, 'schema_name': schema,
                                   'empresa_nome': '', 'email': ''}
    # Teste vencido já foi para a tela de planos no login_required
    if not user.get('schema_name'):
        user['schema_name'] = schema
        try:
            conn = _conn()
            c = conn.cursor()
            c.execute('UPDATE users SET schema_name=%s WHERE id=%s',
                      (schema, uid))
            conn.commit()
            conn.close()
        except Exception:
            pass
    schema = user['schema_name']
    stats = get_stats(schema)
    _ligar_robo_primeira_vez_ao_fundo(schema)
    # Cadastro pelo botão "Baixe 20 contatos grátis": os contatos já estão aqui
    entrega = session.pop('primeira_entrega', None)
    recem_cadastrado = session.pop('just_registered', False) if entrega else False
    # O aviso do worker é para o operador: o cliente não tem como religar o
    # PC com a base, e um "está parado" no painel dele só parece app quebrado
    return render_template('dashboard.html',
                           worker_receita=(_status_worker_receita()
                                           if session.get('admin_auth') else None),
                           bot=schema,
                           user=user,
                           stats=stats,
                           name=user.get('empresa_nome') or 'Minha Empresa',
                           label='Leads',
                           color='#6366f1',
                           color_dim='rgba(99,102,241,.08)',
                           color_bd='rgba(99,102,241,.18)',
                           ga_id=GA_MEASUREMENT_ID,
                           teste=_info_teste(user), entrega=entrega,
                           recem_cadastrado=recem_cadastrado,
                           mp_public_key=MP_PUBLIC_KEY)


@app.route('/configurar')
@login_required
def config_page():
    user = get_current_user()
    schema = _get_schema()
    if not schema and user:
        schema = user.get('schema_name')
    cfg = get_bot_config(schema) if schema else {}
    just_registered = session.pop('just_registered', False)
    return render_template('config.html', user=user, cfg=cfg,
                           just_registered=just_registered,
                           oauth_google=_oauth_ativo('google'),
                           oauth_microsoft=_oauth_ativo('microsoft'),
                           unipile_ativo=_unipile_ativo(),
                           dominio_ativo=bool(os.environ.get('RESEND_API_KEY')),
                           email_ok=request.args.get('email_ok', ''),
                           email_erro=request.args.get('email_erro', ''),
                           teste=_info_teste(user),
                           assinatura=_assinatura_da_tela(user),
                           ga_id=GA_MEASUREMENT_ID)


def _assinatura_da_tela(user):
    """Cartão "Cobrança automática" da configuração, ou None sem assinatura."""
    if not user or not user.get('mp_assinatura_id'):
        return None
    status = user.get('mp_assinatura_status') or 'pending'
    no_teste = (user.get('plano') or 'trial') == 'trial'
    valor = _oferta.reais(user.get('mp_assinatura_valor') or MP_PLANOS[_cartao.PLANO]['valor'])
    data = ''
    if no_teste and user.get('mp_assinatura_inicio'):
        data = (user['mp_assinatura_inicio'] - _dt.timedelta(hours=3)).strftime('%d/%m')
    titulos = {
        'authorized': ('Ativa.', f'A 1ª cobrança, de {valor}, é em {data}.' if data
                       else f'O Mercado Pago cobra {valor} por mês no cartão cadastrado.'),
        'pending': ('Cartão ainda não confirmado.', 'O Mercado Pago não confirmou o cadastro do cartão.'),
        'paused': ('Pausada no Mercado Pago.', 'Nenhuma cobrança é feita enquanto estiver pausada.'),
        'cancelled': ('Cancelada.', 'Nenhuma cobrança nova será feita.'),
    }
    titulo, detalhe = titulos.get(status, titulos['pending'])
    return {'titulo': titulo, 'detalhe': detalhe, 'no_teste': no_teste,
            'ativa': status in ('authorized', 'pending', 'paused')}


# =============================================================================
# ROUTES — API (requer sessão ou token)
# =============================================================================

@app.route('/api/<bot>/stats')
@login_required
def api_stats(bot):
    return jsonify(get_stats(_get_schema()))


@app.route('/api/pipeline')
@login_required
def api_pipeline():
    schema = _get_schema()
    if not schema:
        return jsonify({})
    stages = ['novo', 'contactada', 'respondeu', 'qualificado', 'demo', 'convertido']
    per_page = request.args.get('per_page', 50, type=int)
    conn = None
    try:
        conn = _conn(schema)
        c = conn.cursor()
        result = {}
        for st in stages:
            page = request.args.get(f'page_{st}', 1, type=int)
            offset = (page - 1) * per_page
            c.execute("SELECT COUNT(*) AS total FROM empresas WHERE status=%s", (st,))
            total = c.fetchone()['total']
            c.execute("""SELECT e.id, e.nome_fantasia, e.segmento, e.cidade, e.estado,
                                e.telefone, e.whatsapp, e.email, e.score, e.status,
                                e.email_enviado, e.wa_enviado,
                                e.encontrado_em, e.cnpj, e.observacoes,
                                e.website,
                                (SELECT ct.nome || ' - ' || ct.cargo
                                 FROM contatos ct WHERE ct.empresa_id = e.id AND ct.decisor = 1
                                 LIMIT 1) AS _decisor
                         FROM empresas e WHERE e.status=%s
                         ORDER BY e.score DESC, e.encontrado_em DESC
                         LIMIT %s OFFSET %s""", (st, per_page, offset))
            result[st] = {
                'leads': [_serialize_row(dict(r)) for r in c.fetchall()],
                'total': total,
                'page': page,
                'pages': max(1, (total + per_page - 1) // per_page)
            }
        return jsonify(result)
    except Exception as e:
        logger.error(f'pipeline/{schema}: {e}')
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/api/<bot>/leads')
@login_required
def api_leads(bot):
    schema = _get_schema()
    page = max(1, request.args.get('page', 1, type=int) or 1)
    per_page = request.args.get('per_page', 50, type=int) or 50
    per_page = max(1, min(per_page, 1000))  # teto pra nao derrubar o servidor
    return jsonify(get_leads(schema, per_page=per_page, page=page))


@app.route('/api/<bot>/logs')
@login_required
def api_logs(bot):
    return jsonify(get_logs(_get_schema()))


@app.route('/api/<bot>/status')
@login_required
def api_bot_status(bot):
    schema = _get_schema()
    _varrer_orfaos()
    wa_proc = _procs.get(schema, {}).get('wa')
    wa_exit = None
    if wa_proc is not None and wa_proc.poll() is not None:
        wa_exit = wa_proc.returncode
        _procs.setdefault(schema, {})['wa'] = None
    wa_running = _proc_running(schema, 'wa')
    # Estado real do WhatsApp (não só se o processo está vivo). O arquivo
    # é do próprio cliente — antes era um só para todos.
    wa_real_status = None
    wa_detail = None
    try:
        sf = _regras.caminhos_wa(_BOT_DIR, schema)['status']
    except ValueError:
        sf = None
    if wa_running:
        try:
            with open(sf, 'r', encoding='utf-8') as f:
                ws = json.load(f)
            wa_real_status = ws.get('status')
            wa_detail = ws.get('detail')
        except Exception:
            wa_real_status = 'iniciando'
    elif sf:
        # Limpa status file quando processo não está rodando
        try:
            if os.path.exists(sf):
                os.remove(sf)
        except Exception:
            pass
    return jsonify({
        'busca': _proc_running(schema, 'busca'),
        'wa': wa_running,
        'wa_exit': wa_exit,
        'wa_status': wa_real_status,
        'wa_detail': wa_detail,
        'linkedin': _proc_running(schema, 'linkedin'),
    })


@app.route('/api/<bot>/qr')
@login_required
def api_bot_qr(bot):
    # Só o QR do próprio cliente (schema da sessão, nunca o da URL)
    try:
        qr_path = _regras.caminhos_wa(_BOT_DIR, _get_schema())['qr']
    except ValueError:
        return '', 404
    if os.path.exists(qr_path):
        return send_file(qr_path, mimetype='image/png',
                         max_age=0)
    return '', 404


@app.route('/api/<bot>/start', methods=['POST'])
@login_required
def api_bot_start(bot):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    canal = data.get('canal', 'busca')
    if canal not in ('busca', 'linkedin', 'wa'):
        return jsonify({'error': 'canal inválido (busca|linkedin|wa)'}), 400
    if _proc_running(schema, canal):
        return jsonify({'status': 'already_running'})
    try:
        proc = _iniciar_bot(schema, canal)
    except Exception:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    return jsonify({'status': 'started', 'pid': proc.pid, 'canal': canal})


def _iniciar_bot(schema, canal):
    _matar_chromium_orfao()
    log_path = _bot_log_path(schema, canal)
    _cortar_log(log_path)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    log_file = open(log_path, 'a', encoding='utf-8')
    try:
        proc = subprocess.Popen(
            [sys.executable, '-u', _BOT_SCRIPTS[canal], '--schema', schema],
            cwd=_BOT_DIR, stdout=log_file, stderr=subprocess.STDOUT,
            # Grupo próprio: o /stop derruba o robô e tudo o que ele abriu
            start_new_session=True,
        )
    finally:
        log_file.close()  # o robô herdou o descritor; o worker não precisa
    _procs.setdefault(schema, {})
    _procs[schema][canal] = proc
    try:
        os.makedirs(os.path.dirname(_bot_pid_path(schema, canal)), exist_ok=True)
        with open(_bot_pid_path(schema, canal), 'w') as f:
            f.write(str(proc.pid))
    except OSError:
        logger.warning(f'Não gravou o PID do robô {canal} de {schema}')
    _bot_lembrar(schema, canal, ligado=True)
    return proc


# Cada deploy reinicia o container e mata os robôs; sem isto, todo cliente
# ficava "Parado" sem saber por quê. O robô de busca que o cliente deixou
# ligado volta sozinho no boot (o de WhatsApp não: precisa do QR Code).
def _bot_lembrar(schema, canal, ligado):
    if not DATABASE_URL:
        return
    try:
        with _conn() as conn:
            with conn.cursor() as c:
                c.execute("CREATE TABLE IF NOT EXISTS bots_ligados ("
                          "schema_name TEXT, canal TEXT, "
                          "desde TIMESTAMPTZ DEFAULT now(), "
                          "PRIMARY KEY (schema_name, canal))")
                if ligado:
                    c.execute("INSERT INTO bots_ligados (schema_name, canal) "
                              "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                              (schema, canal))
                else:
                    c.execute("DELETE FROM bots_ligados WHERE schema_name = %s "
                              "AND canal = %s", (schema, canal))
            conn.commit()
    except Exception:
        logger.exception('bots_ligados: falha ao gravar')


def _bots_semear_primeira_vez(c):
    """Primeiro boot com bots_ligados: considera ligado o robô de busca que
    registrou busca nas últimas 48 h (os deploys de 02/11 derrubaram esses
    robôs antes de existir o registro)."""
    c.execute("CREATE TABLE IF NOT EXISTS bots_ligados ("
              "schema_name TEXT, canal TEXT, desde TIMESTAMPTZ DEFAULT now(), "
              "PRIMARY KEY (schema_name, canal))")
    c.execute("SELECT schema_name FROM users WHERE schema_name ~ '^emp_[0-9]+$'")
    for (schema,) in [tuple(r.values()) for r in c.fetchall()]:
        c.execute("SELECT to_regclass(%s) AS t", (f'{schema}.logs',))
        if not c.fetchone()['t']:
            continue
        c.execute(psql.SQL("SELECT 1 FROM {}.logs WHERE mensagem LIKE 'Busca:%%' "
                           "AND timestamp > NOW() - INTERVAL '48 hours' LIMIT 1")
                  .format(psql.Identifier(schema)))
        if c.fetchone():
            c.execute("INSERT INTO bots_ligados (schema_name, canal) "
                      "VALUES (%s, 'busca') ON CONFLICT DO NOTHING", (schema,))


def _bots_religar_no_boot():
    time.sleep(30)  # app no ar antes de abrir os robôs
    try:
        with _conn() as conn:
            with conn.cursor() as c:
                c.execute("SELECT to_regclass('public.bots_ligados') AS t")
                if not c.fetchone()['t']:
                    _bots_semear_primeira_vez(c)
                    conn.commit()
                c.execute("SELECT b.schema_name FROM bots_ligados b "
                          "JOIN users u ON u.schema_name = b.schema_name "
                          "WHERE b.canal = 'busca' AND u.ativo = TRUE "
                          "AND (u.plano_expira IS NULL OR u.plano_expira > now())")
                schemas = [r['schema_name'] for r in c.fetchall()]
        for schema in schemas:
            if not _proc_running(schema, 'busca'):
                _iniciar_bot(schema, 'busca')
                time.sleep(3)  # não abre todos de uma vez
        if schemas:
            logger.info(f'robôs de busca religados após o deploy: {len(schemas)}')
    except Exception:
        logger.exception('falha ao religar robôs no boot')


if DATABASE_URL and os.environ.get('RAILWAY_ENVIRONMENT_ID'):
    threading.Thread(target=_bots_religar_no_boot, daemon=True).start()


_ligar_trava = threading.Lock()
_ligar_em_andamento = set()  # uma tentativa por conta de cada vez
_ligar_dispensados = set()   # já tem lead ou o robô já rodou: não volta a olhar


def _ligar_robo_primeira_vez(schema, apos_entrega=False):
    """Metade de quem se cadastrava nunca recebia um lead: configurava e não
    clicava em "iniciar" (28 das 31 contas sem lead em 05/11/2026). O robô de
    busca liga sozinho na primeira vez. Só em conta sem lead nenhum e cujo
    robô nunca rodou, para não religar quem desligou de propósito.
    apos_entrega: a conta acabou de nascer com os contatos da primeira busca
    (página de segmento x cidade); o robô liga mesmo com esses leads."""
    if (not DATABASE_URL or not re.match(r'^emp_\d+$', schema or '')
            or schema in _ligar_dispensados):
        return False
    # Trava por conta, não global: gerar termos pela IA leva segundos e não
    # pode segurar a primeira vez de outro cliente
    with _ligar_trava:
        if schema in _ligar_em_andamento:
            return False
        _ligar_em_andamento.add(schema)
    try:
        if _proc_running(schema, 'busca'):
            return False
        with _conn() as conn:
            c = conn.cursor()
            c.execute("SELECT 1 FROM users WHERE schema_name = %s AND ativo = TRUE "
                      "AND (plano_expira IS NULL OR plano_expira > NOW())", (schema,))
            if not c.fetchone():
                return False
        with _conn(schema) as conn:
            c = conn.cursor()
            for tabela in ('empresas', 'logs', 'bot_config'):
                c.execute('SELECT to_regclass(%s) AS t', (f'{schema}.{tabela}',))
                if not c.fetchone()['t']:
                    return False
            c.execute('SELECT EXISTS (SELECT 1 FROM empresas) AS leads, '
                      'EXISTS (SELECT 1 FROM logs) AS rodou')
            r = c.fetchone()
        if (r['leads'] or r['rodou']) and not apos_entrega:
            _ligar_dispensados.add(schema)
            return False
        cfg = get_bot_config(schema)
        termos = cfg.get('termos_busca') or []
        if isinstance(termos, str):
            termos = json.loads(termos or '[]')
        if not termos:
            # Sem termos o robô cairia na lista genérica de indústria, que
            # não tem nada a ver com o cliente: gera a partir da descrição
            if not (cfg.get('descricao') or '').strip():
                return False
            gerado = _gerar_termos(cfg.get('empresa_nome') or '', cfg['descricao'],
                                   cfg.get('website') or '',
                                   cfg.get('estados_atuacao') or [])
            termos = gerado.get('termos') or []
            if not termos:
                return False
            with _conn(schema) as conn:
                c = conn.cursor()
                c.execute('UPDATE bot_config SET termos_busca = %s',
                          (psycopg2.extras.Json(termos),))
                conn.commit()
                if gerado.get('evitar'):
                    try:
                        c.execute('UPDATE bot_config SET segmentos_evitar = %s',
                                  (psycopg2.extras.Json(gerado['evitar']),))
                        conn.commit()
                    except Exception:
                        conn.rollback()
        _iniciar_bot(schema, 'busca')
        _ligar_dispensados.add(schema)
        logger.info(f'robô de busca ligado sozinho na primeira vez: {schema}')
        return True
    except Exception:
        logger.exception(f'falha ao ligar o robô na primeira vez: {schema}')
        return False
    finally:
        with _ligar_trava:
            _ligar_em_andamento.discard(schema)


def _ligar_robo_primeira_vez_ao_fundo(schema, apos_entrega=False):
    # Gerar termos pode levar segundos (IA): não segura a página
    if schema and schema not in _ligar_dispensados and DATABASE_URL:
        threading.Thread(target=_ligar_robo_primeira_vez, args=(schema, apos_entrega),
                         daemon=True).start()


@app.route('/api/<bot>/stop', methods=['POST'])
@login_required
def api_bot_stop(bot):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    canal = data.get('canal', 'busca')
    if canal not in _BOT_SCRIPTS:
        return jsonify({'error': 'canal inválido (busca|linkedin|wa)'}), 400
    was_running = _parar_bot(schema, canal)
    _bot_lembrar(schema, canal, ligado=False)  # parado pelo cliente: não religa no deploy
    return jsonify({'status': 'stopped', 'canal': canal, 'was_running': was_running})


@app.route('/api/<bot>/console')
@login_required
def api_bot_console(bot):
    canal = request.args.get('canal', 'busca')
    if canal not in _BOT_SCRIPTS:
        return jsonify({'lines': []})
    n = max(1, min(request.args.get('n', 60, type=int) or 60, 1000))
    log_path = _bot_log_path(_get_schema(), canal)
    try:
        _cortar_log(log_path)
        return jsonify({'lines': _ultimas_linhas(log_path, n)})
    except FileNotFoundError:
        return jsonify({'lines': []})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'lines': [], 'error': 'Erro interno'})


# --- Lead CRUD ---

@app.route('/api/<bot>/add-lead', methods=['POST'])
@login_required
def api_add_lead(bot):
    schema = _get_schema()
    ok, msg = _check_lead_limit(schema)
    if not ok:
        return jsonify({'error': msg, 'limit_reached': True}), 403
    data = request.get_json(silent=True) or {}
    nome = (data.get('nome_fantasia') or '').strip()
    if not nome:
        return jsonify({'error': 'nome_fantasia obrigatorio'}), 400
    conn = None
    try:
        conn = _conn(schema)
        c = conn.cursor()
        wa = (data.get('whatsapp') or '').strip() or None
        if wa:
            c.execute('SELECT id FROM empresas WHERE whatsapp = %s', (wa,))
            ex = c.fetchone()
            if ex:
                return jsonify({'ok': True, 'id': ex['id'], 'msg': 'ja existe'})
        c.execute("""INSERT INTO empresas
            (nome_fantasia, whatsapp, email, telefone, segmento, fonte, score, status,
             cnpj, observacoes, website, cidade, estado)
            VALUES (%s,%s,%s,%s,%s,'manual',%s,'novo',%s,%s,%s,%s,%s) RETURNING id""",
                  (nome, wa, data.get('email') or None,
                   data.get('telefone'), data.get('segmento', ''), data.get('score', 50),
                   data.get('cnpj') or None, data.get('observacoes') or None,
                   data.get('website') or None, data.get('cidade') or None,
                   data.get('estado') or None))
        new_id = c.fetchone()['id']
        conn.commit()
        return jsonify({'ok': True, 'id': new_id})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/api/<bot>/lead/<int:lead_id>', methods=['PUT'])
@login_required
def api_update_lead(bot, lead_id):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    allowed = {'nome_fantasia', 'whatsapp', 'telefone', 'email', 'segmento',
               'status', 'score', 'cidade', 'estado', 'website', 'linkedin',
               'instagram', 'porte', 'demo_status', 'cnpj', 'observacoes'}
    fields = {k: v for k, v in data.items() if k in allowed}
    if not fields:
        return jsonify({'error': 'nenhum campo valido'}), 400
    conn = None
    try:
        conn = _conn(schema)
        c = conn.cursor()
        # Auto-log status change as atividade
        if 'status' in fields:
            c.execute('SELECT status FROM empresas WHERE id = %s', (lead_id,))
            old = c.fetchone()
            old_st = old['status'] if old else '?'
            new_st = fields['status']
            if old_st != new_st:
                c.execute("""INSERT INTO atividades
                    (empresa_id, tipo, descricao, dados)
                    VALUES (%s, 'status_change', %s, %s)""",
                    (lead_id, f'{old_st} -> {new_st}',
                     json.dumps({'de': old_st, 'para': new_st})))
                # Auto-enroll em sequências ativas
                if new_st == 'contactada':
                    c.execute("""SELECT id, passos
                        FROM sequencias WHERE ativo = TRUE""")
                    for seq in c.fetchall():
                        ps = seq['passos']
                        if isinstance(ps, str):
                            ps = json.loads(ps)
                        if ps:
                            d0 = ps[0].get('dia', 0)
                            try:
                                c.execute("""INSERT INTO
                                    sequencia_leads
                                    (sequencia_id, empresa_id,
                                     passo_atual, proximo_envio)
                                    VALUES (%s, %s, 0,
                                        NOW() + INTERVAL '%s days')
                                    ON CONFLICT
                                    (sequencia_id, empresa_id)
                                    DO NOTHING""",
                                    (seq['id'], lead_id, d0))
                            except Exception:
                                pass
        # Auto-log observacoes as note
        if 'observacoes' in fields and fields['observacoes']:
            c.execute("""INSERT INTO atividades (empresa_id, tipo, descricao)
                         VALUES (%s, 'nota', %s)""",
                      (lead_id, fields['observacoes']))
        sets = ', '.join(f'{k} = %s' for k in fields)
        c.execute(f'UPDATE empresas SET {sets} WHERE id = %s', list(fields.values()) + [lead_id])
        conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/api/<bot>/lead/<int:lead_id>', methods=['DELETE'])
@login_required
def api_delete_lead(bot, lead_id):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('DELETE FROM interacoes WHERE empresa_id = %s', (lead_id,))
        c.execute('DELETE FROM contatos WHERE empresa_id = %s', (lead_id,))
        c.execute('DELETE FROM empresas WHERE id = %s', (lead_id,))
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/clear-all', methods=['POST'])
@login_required
def api_clear_all(bot):
    """Limpa todos os leads, contatos, interações, buscas, logs e contadores."""
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('DELETE FROM atividades')
        c.execute('DELETE FROM tarefas')
        c.execute('DELETE FROM interacoes')
        c.execute('DELETE FROM contatos')
        c.execute('DELETE FROM leads_linkedin')
        c.execute('DELETE FROM empresas')
        c.execute('DELETE FROM buscas')
        c.execute('DELETE FROM logs')
        c.execute('DELETE FROM acoes_diarias')
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'msg': 'Tudo limpo'})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# --- Atividades (Timeline) ---

@app.route('/api/<bot>/lead/<int:lead_id>/atividades')
@login_required
def api_lead_atividades(bot, lead_id):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""SELECT id, tipo, descricao, dados, criado_em
                     FROM atividades WHERE empresa_id = %s
                     ORDER BY criado_em DESC LIMIT 50""", (lead_id,))
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return jsonify(rows)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/lead/<int:lead_id>/atividade', methods=['POST'])
@login_required
def api_add_atividade(bot, lead_id):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    tipo = data.get('tipo', 'nota')
    descricao = (data.get('descricao') or '').strip()
    if not descricao:
        return jsonify({'error': 'descricao obrigatória'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""INSERT INTO atividades (empresa_id, tipo, descricao, dados)
                     VALUES (%s, %s, %s, %s) RETURNING id""",
                  (lead_id, tipo, descricao, json.dumps(data.get('dados') or {})))
        aid = c.fetchone()['id']
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'id': aid})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# --- Tarefas ---

@app.route('/api/<bot>/lead/<int:lead_id>/tarefas')
@login_required
def api_lead_tarefas(bot, lead_id):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""SELECT id, tipo, descricao, data_vencimento, concluida, criado_em
                     FROM tarefas WHERE empresa_id = %s
                     ORDER BY concluida ASC, data_vencimento ASC NULLS LAST""", (lead_id,))
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return jsonify(rows)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/lead/<int:lead_id>/tarefa', methods=['POST'])
@login_required
def api_add_tarefa(bot, lead_id):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    descricao = (data.get('descricao') or '').strip()
    if not descricao:
        return jsonify({'error': 'descricao obrigatória'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""INSERT INTO tarefas (empresa_id, tipo, descricao, data_vencimento)
                     VALUES (%s, %s, %s, %s) RETURNING id""",
                  (lead_id, data.get('tipo', 'outro'), descricao,
                   data.get('data_vencimento') or None))
        tid = c.fetchone()['id']
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'id': tid})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/tarefa/<int:tarefa_id>', methods=['PUT'])
@login_required
def api_update_tarefa(bot, tarefa_id):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    try:
        conn = _conn(schema)
        c = conn.cursor()
        if 'concluida' in data:
            c.execute("""UPDATE tarefas SET concluida = %s,
                         concluida_em = CASE WHEN %s THEN NOW() ELSE NULL END
                         WHERE id = %s""",
                      (data['concluida'], data['concluida'], tarefa_id))
        if 'descricao' in data:
            c.execute('UPDATE tarefas SET descricao = %s WHERE id = %s',
                      (data['descricao'], tarefa_id))
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/tarefa/<int:tarefa_id>', methods=['DELETE'])
@login_required
def api_delete_tarefa(bot, tarefa_id):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('DELETE FROM tarefas WHERE id = %s', (tarefa_id,))
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/tarefas/pendentes')
@login_required
def api_tarefas_pendentes(bot):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""SELECT t.id, t.tipo, t.descricao, t.data_vencimento, t.criado_em,
                            e.nome_fantasia, e.id AS empresa_id
                     FROM tarefas t JOIN empresas e ON t.empresa_id = e.id
                     WHERE t.concluida = FALSE
                     ORDER BY t.data_vencimento ASC NULLS LAST LIMIT 50""")
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return jsonify(rows)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# --- Enriquecimento CNPJ ---

@app.route('/api/<bot>/lead/<int:lead_id>/enriquecer', methods=['POST'])
@login_required
def api_enriquecer_lead(bot, lead_id):
    schema = _get_schema()
    result = _enriquecer_cnpj(schema, lead_id)
    if result.get('ok'):
        return jsonify(result)
    return jsonify(result), 400


# DDD -> UF (deriva o estado do telefone, sem CNPJ/API)
_DDD_UF = {
    '11': 'SP', '12': 'SP', '13': 'SP', '14': 'SP', '15': 'SP', '16': 'SP',
    '17': 'SP', '18': 'SP', '19': 'SP', '21': 'RJ', '22': 'RJ', '24': 'RJ',
    '27': 'ES', '28': 'ES', '31': 'MG', '32': 'MG', '33': 'MG', '34': 'MG',
    '35': 'MG', '37': 'MG', '38': 'MG', '41': 'PR', '42': 'PR', '43': 'PR',
    '44': 'PR', '45': 'PR', '46': 'PR', '47': 'SC', '48': 'SC', '49': 'SC',
    '51': 'RS', '53': 'RS', '54': 'RS', '55': 'RS', '61': 'DF', '62': 'GO',
    '64': 'GO', '63': 'TO', '65': 'MT', '66': 'MT', '67': 'MS', '68': 'AC',
    '69': 'RO', '71': 'BA', '73': 'BA', '74': 'BA', '75': 'BA', '77': 'BA',
    '79': 'SE', '81': 'PE', '87': 'PE', '82': 'AL', '83': 'PB', '84': 'RN',
    '85': 'CE', '88': 'CE', '86': 'PI', '89': 'PI', '91': 'PA', '93': 'PA',
    '94': 'PA', '92': 'AM', '97': 'AM', '95': 'RR', '96': 'AP', '98': 'MA',
    '99': 'MA',
}


def _uf_do_ddd(raw) -> str:
    if not raw:
        return ''
    d = ''.join(ch for ch in str(raw) if ch.isdigit())
    if len(d) > 11 and d.startswith('55'):
        d = d[2:]
    if len(d) < 10:
        return ''
    return _DDD_UF.get(d[:2], '')


def _preencher_estado_por_ddd(schema, lead_id):
    """Preenche e salva o estado pelo DDD do telefone (grátis, sem API)."""
    conn = _conn(schema)
    c = conn.cursor()
    c.execute('SELECT estado, whatsapp, telefone FROM empresas WHERE id=%s',
              (lead_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return {'ok': False, 'error': 'Lead não encontrado'}
    if (row.get('estado') or '').strip():
        conn.close()
        return {'ok': True, 'estado': row['estado'], 'ja_tinha': True}
    uf = _uf_do_ddd(row.get('whatsapp') or row.get('telefone') or '')
    if not uf:
        conn.close()
        return {'ok': False, 'error': 'Sem telefone com DDD válido'}
    c.execute('UPDATE empresas SET estado=%s WHERE id=%s', (uf, lead_id))
    conn.commit()
    conn.close()
    return {'ok': True, 'estado': uf, 'fonte': 'ddd'}


@app.route('/api/<bot>/lead/<int:lead_id>/requalificar', methods=['POST'])
@login_required
def api_requalificar_lead(bot, lead_id):
    """Requalifica fazendo o máximo de graça: com CNPJ -> enriquece
    (estado/situação/sócio via Receita); sem CNPJ -> ao menos preenche o
    estado pelo DDD do telefone."""
    schema = _get_schema()
    passos = {}
    cn = _descobrir_cnpj(schema, lead_id)
    passos['cnpj'] = cn
    if cn.get('ok') and cn.get('cnpj'):
        passos['enriquecimento'] = _enriquecer_cnpj(schema, lead_id)
    else:
        passos['ddd'] = _preencher_estado_por_ddd(schema, lead_id)
    ok = bool(passos.get('enriquecimento', {}).get('ok')
              or passos.get('ddd', {}).get('ok'))
    return jsonify({'ok': ok, 'passos': passos})


def _buscar_redes_decisor(schema, lead_id):
    """Busca LinkedIn/Instagram do decisor via Serper e salva no contato."""
    conn = _conn(schema)
    c = conn.cursor()
    c.execute('SELECT e.nome_fantasia, ct.id AS cid, ct.nome AS cnome '
              'FROM empresas e '
              'JOIN contatos ct ON ct.empresa_id=e.id AND ct.decisor=1 '
              'WHERE e.id=%s LIMIT 1', (lead_id,))
    row = c.fetchone()
    conn.close()
    if not row or not row.get('cnome'):
        return {'ok': False, 'error': 'Lead sem decisor cadastrado'}
    nome = row['cnome']
    empresa = row.get('nome_fantasia') or ''
    found = {'linkedin': None, 'instagram': None}
    r1 = _serper_search(schema, f'{nome} {empresa} linkedin', num=8)
    if r1.get('ok'):
        for it in r1['results']:
            link = it.get('link', '')
            if 'linkedin.com/in/' in link:
                found['linkedin'] = link
                break
    r2 = _serper_search(schema, f'{nome} {empresa} instagram', num=8)
    if r2.get('ok'):
        for it in r2['results']:
            link = it.get('link', '')
            if 'instagram.com/' in link and '/p/' not in link:
                found['instagram'] = link
                break
    if found['linkedin'] or found['instagram']:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('UPDATE contatos SET linkedin=COALESCE(%s,linkedin), '
                  'instagram=COALESCE(%s,instagram) WHERE id=%s',
                  (found['linkedin'], found['instagram'], row['cid']))
        conn.commit()
        conn.close()
    return {'ok': True, **found}


@app.route('/api/<bot>/lead/<int:lead_id>/redes-decisor', methods=['POST'])
@login_required
def api_redes_decisor(bot, lead_id):
    schema = _get_schema()
    return jsonify(_buscar_redes_decisor(schema, lead_id))


# --- Relatórios ---

@app.route('/api/<bot>/relatorios')
@login_required
def api_relatorios(bot):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        # Funil
        c.execute("""SELECT status, COUNT(*) as total
            FROM empresas GROUP BY status""")
        funil_raw = {r['status']: r['total'] for r in c.fetchall()}
        etapas = ['novo', 'contactada', 'respondeu',
                  'qualificado', 'demo', 'convertido']
        funil = []
        for et in etapas:
            funil.append({'etapa': et, 'total': funil_raw.get(et, 0)})

        # Leads por fonte
        c.execute("""SELECT COALESCE(fonte, 'desconhecido') AS fonte,
            COUNT(*) AS total FROM empresas
            GROUP BY fonte ORDER BY total DESC LIMIT 10""")
        por_fonte = [dict(r) for r in c.fetchall()]

        # Leads por dia (ultimos 30 dias)
        c.execute("""SELECT DATE(encontrado_em) AS data,
            COUNT(*) AS total FROM empresas
            WHERE encontrado_em >= NOW() - INTERVAL '30 days'
            GROUP BY DATE(encontrado_em)
            ORDER BY data""")
        por_dia = [{'data': str(r['data']), 'total': r['total']}
                   for r in c.fetchall()]

        # Métricas email
        c.execute("""SELECT
            COUNT(*) FILTER (WHERE email_enviado IS NOT NULL)
                AS emails_enviados,
            COUNT(*) FILTER (WHERE email_enviado IS NOT NULL
                AND status IN ('respondeu','qualificado',
                    'demo','convertido'))
                AS emails_respondidos
            FROM empresas""")
        em = dict(c.fetchone())

        # Métricas WhatsApp
        c.execute("""SELECT
            COUNT(*) FILTER (WHERE wa_enviado IS NOT NULL)
                AS wa_enviados,
            COUNT(*) FILTER (WHERE wa_enviado IS NOT NULL
                AND status IN ('respondeu','qualificado',
                    'demo','convertido'))
                AS wa_respondidos
            FROM empresas""")
        wm = dict(c.fetchone())

        # Top termos de busca
        c.execute("""SELECT termo,
            SUM(resultados) AS total_resultados,
            COUNT(*) AS vezes_buscado
            FROM buscas GROUP BY termo
            ORDER BY total_resultados DESC LIMIT 15""")
        top_termos = [dict(r) for r in c.fetchall()]

        # Tempo médio por etapa (via atividades)
        c.execute("""WITH diffs AS (
            SELECT dados->>'de' AS de_st,
                   dados->>'para' AS para_st,
                   criado_em - LAG(criado_em) OVER
                       (PARTITION BY empresa_id
                        ORDER BY criado_em) AS diff
            FROM atividades WHERE tipo = 'status_change'
        )
        SELECT de_st, para_st,
            AVG(EXTRACT(EPOCH FROM diff)) / 3600.0
                AS avg_horas
        FROM diffs WHERE diff IS NOT NULL
        GROUP BY de_st, para_st
        ORDER BY avg_horas""")
        tempo_etapas = [{'de': r['de_st'],
                         'para': r['para_st'],
                         'horas': round(r['avg_horas'] or 0, 1)}
                        for r in c.fetchall()]

        # Enriquecimento
        c.execute("""SELECT
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE enriquecido = TRUE)
                AS enriquecidos
            FROM empresas""")
        enr = dict(c.fetchone())

        # Sequências
        c.execute("""SELECT
            COUNT(*) AS total_sequencias,
            (SELECT COUNT(*) FROM sequencia_leads
                WHERE status = 'ativo') AS leads_ativos,
            (SELECT COUNT(*) FROM sequencia_leads
                WHERE status = 'concluido') AS leads_concluidos
            FROM sequencias WHERE ativo = TRUE""")
        seq_row = c.fetchone()
        seq_metrics = dict(seq_row) if seq_row else {
            'total_sequencias': 0,
            'leads_ativos': 0,
            'leads_concluidos': 0}

        conn.close()
        total = sum(f['total'] for f in funil)
        return jsonify({
            'funil': funil, 'total_leads': total,
            'por_fonte': por_fonte, 'por_dia': por_dia,
            'email': em, 'whatsapp': wm,
            'top_termos': top_termos,
            'tempo_etapas': tempo_etapas,
            'enriquecimento': enr,
            'sequencias': seq_metrics,
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# --- Sequências de Email ---

@app.route('/api/<bot>/sequencias')
@login_required
def api_list_sequencias(bot):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""SELECT s.*,
            (SELECT COUNT(*) FROM sequencia_leads sl
             WHERE sl.sequencia_id = s.id
             AND sl.status = 'ativo') AS leads_ativos,
            (SELECT COUNT(*) FROM sequencia_leads sl
             WHERE sl.sequencia_id = s.id) AS leads_total
            FROM sequencias s ORDER BY s.criado_em DESC""")
        rows = [_serialize_row(dict(r)) for r in c.fetchall()]
        conn.close()
        return jsonify(rows)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/sequencias', methods=['POST'])
@login_required
def api_create_sequencia(bot):
    ok, msg = _check_feature('sequencias')
    if not ok:
        return jsonify({'error': msg}), 403
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    nome = data.get('nome', '').strip()
    passos = data.get('passos', [])
    if not nome:
        return jsonify({'error': 'nome obrigatorio'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""INSERT INTO sequencias (nome, passos)
            VALUES (%s, %s) RETURNING id""",
            (nome, json.dumps(passos)))
        seq_id = c.fetchone()['id']
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'id': seq_id})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/sequencia/<int:seq_id>', methods=['PUT'])
@login_required
def api_update_sequencia(bot, seq_id):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    try:
        conn = _conn(schema)
        c = conn.cursor()
        sets, vals = [], []
        if 'nome' in data:
            sets.append('nome = %s')
            vals.append(data['nome'])
        if 'passos' in data:
            sets.append('passos = %s')
            vals.append(json.dumps(data['passos']))
        if 'ativo' in data:
            sets.append('ativo = %s')
            vals.append(data['ativo'])
        sets.append('atualizado_em = NOW()')
        vals.append(seq_id)
        c.execute(f"UPDATE sequencias SET {', '.join(sets)}"
                  f" WHERE id = %s", vals)
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/sequencia/<int:seq_id>', methods=['DELETE'])
@login_required
def api_delete_sequencia(bot, seq_id):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('DELETE FROM sequencias WHERE id = %s', (seq_id,))
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/sequencia/<int:seq_id>/enroll',
           methods=['POST'])
@login_required
def api_enroll_leads(bot, seq_id):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    lead_ids = data.get('lead_ids', [])
    if not lead_ids:
        return jsonify({'error': 'nenhum lead'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('SELECT passos FROM sequencias WHERE id = %s',
                  (seq_id,))
        seq = c.fetchone()
        if not seq:
            conn.close()
            return jsonify({'error': 'sequencia nao encontrada'}), 404
        passos = seq['passos']
        if isinstance(passos, str):
            passos = json.loads(passos)
        dia_0 = passos[0].get('dia', 0) if passos else 0
        enrolled = 0
        for lid in lead_ids:
            try:
                c.execute("""INSERT INTO sequencia_leads
                    (sequencia_id, empresa_id, passo_atual,
                     proximo_envio)
                    VALUES (%s, %s, 0,
                        NOW() + INTERVAL '%s days')
                    ON CONFLICT (sequencia_id, empresa_id)
                    DO NOTHING""",
                    (seq_id, lid, dia_0))
                enrolled += 1
            except Exception:
                conn.rollback()
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'enrolled': enrolled})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/sequencia/<int:seq_id>/leads')
@login_required
def api_sequencia_leads(bot, seq_id):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""SELECT sl.*, e.nome_fantasia, e.email
            FROM sequencia_leads sl
            JOIN empresas e ON sl.empresa_id = e.id
            WHERE sl.sequencia_id = %s
            ORDER BY sl.proximo_envio ASC""", (seq_id,))
        rows = [_serialize_row(dict(r)) for r in c.fetchall()]
        conn.close()
        return jsonify(rows)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/sequencias/processar', methods=['POST'])
@login_required
def api_processar_sequencias(bot):
    ok, msg = _check_feature('sequencias')
    if not ok:
        return jsonify({'error': msg}), 403
    schema = _get_schema()
    return _processar_sequencias_schema(schema)


def _processar_sequencias_schema(schema):
    """Processa envios pendentes de sequencias."""
    ecfg = _get_email_config(schema)
    has_smtp = ecfg.get('smtp_host') and ecfg.get('smtp_user')
    has_resend = bool(ecfg.get('resend_api_key'))
    if not has_smtp and not has_resend:
        return jsonify({'error': 'Email nao configurado'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""SELECT sl.id, sl.sequencia_id, sl.empresa_id,
            sl.passo_atual, s.passos, s.nome AS seq_nome,
            e.nome_fantasia, e.email
            FROM sequencia_leads sl
            JOIN sequencias s ON sl.sequencia_id = s.id
            JOIN empresas e ON sl.empresa_id = e.id
            WHERE sl.status = 'ativo'
            AND sl.proximo_envio <= NOW()
            AND e.email IS NOT NULL
            AND s.ativo = TRUE
            ORDER BY sl.proximo_envio ASC
            LIMIT 50""")
        pendentes = c.fetchall()
        enviados = erros = 0
        for p in pendentes:
            passos = p['passos']
            if isinstance(passos, str):
                passos = json.loads(passos)
            idx = p['passo_atual']
            if idx >= len(passos):
                c.execute("""UPDATE sequencia_leads
                    SET status = 'concluido',
                    atualizado_em = NOW()
                    WHERE id = %s""", (p['id'],))
                continue
            passo = passos[idx]
            nome = p['nome_fantasia'] or 'empresa'
            link_agenda = _get_link_agenda(schema, p['empresa_id'])
            track_token = _get_email_track_token(schema, p['empresa_id'])
            seq_base_url = os.environ.get('BASE_URL', 'https://www.turbovenda.com.br')
            track_open_url = f'{seq_base_url}/t/{track_token}/open.png'
            track_click_url = f'{seq_base_url}/t/{track_token}/click?url={_urlquote(link_agenda, safe="")}'
            assunto = (passo.get('assunto', '')
                .replace('{{nome}}', nome)
                .replace('{nome}', nome)
                .replace('{{link_agenda}}', track_click_url)
                .replace('{link_agenda}', track_click_url))
            raw_msg = passo.get('mensagem') or passo.get('html_template') or ''
            raw_msg = (raw_msg
                .replace('{{nome}}', nome)
                .replace('{nome}', nome)
                .replace('{{link_agenda}}', track_click_url)
                .replace('{link_agenda}', track_click_url))
            if '<html' not in raw_msg.lower() and '<body' not in raw_msg.lower():
                html = '<div style="font-family:sans-serif;font-size:14px;color:#333">' + raw_msg.replace('\n', '<br>') + '</div>'
            else:
                html = raw_msg
            html = _inject_tracking_pixel(html, track_open_url)
            try:
                ok = _send_email(ecfg, p['email'], nome,
                                 assunto, html)
                if ok:
                    enviados += 1
                    next_idx = idx + 1
                    if next_idx >= len(passos):
                        c.execute("""UPDATE sequencia_leads
                            SET passo_atual = %s,
                            status = 'concluido',
                            atualizado_em = NOW()
                            WHERE id = %s""",
                            (next_idx, p['id']))
                    else:
                        next_dia = passos[next_idx].get('dia', 0)
                        dias_diff = next_dia - passo.get('dia', 0)
                        c.execute("""UPDATE sequencia_leads
                            SET passo_atual = %s,
                            proximo_envio = NOW()
                                + INTERVAL '%s days',
                            atualizado_em = NOW()
                            WHERE id = %s""",
                            (next_idx, dias_diff, p['id']))
                    c.execute("""UPDATE empresas
                        SET email_enviado = NOW(),
                        status = CASE WHEN status = 'novo'
                            THEN 'contactada' ELSE status END
                        WHERE id = %s""", (p['empresa_id'],))
                    c.execute("""INSERT INTO atividades
                        (empresa_id, tipo, descricao) VALUES
                        (%s, 'sequencia', %s)""",
                        (p['empresa_id'],
                         f"Seq '{p['seq_nome']}' passo "
                         f"{idx+1}: {assunto}"))
                else:
                    erros += 1
            except Exception as e:
                logger.error(f'seq: {e}')
                erros += 1
        conn.commit()
        conn.close()
        return jsonify({'ok': True,
                        'enviados': enviados, 'erros': erros})
    except Exception as e:
        import traceback
        traceback.print_exc()
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# --- CSV Export ---

@app.route('/api/<bot>/leads/export')
@login_required
def api_export_leads(bot):
    import io
    import csv
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""SELECT e.nome_fantasia, e.cnpj, e.telefone, e.whatsapp, e.email,
                            e.website, e.cidade, e.estado, e.segmento, e.score, e.status,
                            e.situacao_cadastral,
                            e.observacoes, e.encontrado_em, e.email_enviado,
                            (SELECT ct.nome || ' - ' || ct.cargo
                             FROM contatos ct WHERE ct.empresa_id = e.id AND ct.decisor = 1
                             LIMIT 1) AS decisor,
                            (SELECT ct.linkedin FROM contatos ct
                             WHERE ct.empresa_id = e.id AND ct.decisor = 1
                             LIMIT 1) AS decisor_linkedin
                     FROM empresas e ORDER BY e.encontrado_em DESC""")
        rows = [limpar_contatos(dict(r)) for r in c.fetchall()]
        conn.close()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['Empresa', 'CNPJ', 'Telefone', 'WhatsApp', 'Email',
                         'Website', 'Cidade', 'Estado', 'Segmento', 'Score', 'Status',
                         'Situação', 'Observações', 'Encontrado em',
                         'Email enviado', 'Decisor', 'LinkedIn Decisor'])
        for r in rows:
            writer.writerow([r.get('nome_fantasia', ''), r.get('cnpj', ''),
                             _fmt_tel(r.get('telefone', '')),
                             _fmt_tel(r.get('whatsapp', '')),
                             r.get('email', ''), r.get('website', ''),
                             r.get('cidade', ''), r.get('estado', ''),
                             r.get('segmento', ''), r.get('score', ''),
                             r.get('status', ''),
                             r.get('situacao_cadastral', ''),
                             r.get('observacoes', ''),
                             str(r.get('encontrado_em') or ''),
                             str(r.get('email_enviado') or ''),
                             r.get('decisor', ''),
                             r.get('decisor_linkedin', '')])
        from flask import Response
        return Response(output.getvalue(),
                        mimetype='text/csv',
                        headers={'Content-Disposition': 'attachment;filename=leads.csv'})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# --- Bulk Actions ---

@app.route('/api/<bot>/leads/bulk', methods=['POST'])
@login_required
def api_bulk_action(bot):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    ids = data.get('ids', [])
    action = data.get('action', '')
    if not ids:
        return jsonify({'error': 'nenhum lead selecionado'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        ph = ','.join(['%s'] * len(ids))
        if action == 'delete':
            c.execute(f'DELETE FROM atividades WHERE empresa_id IN ({ph})', ids)
            c.execute(f'DELETE FROM tarefas WHERE empresa_id IN ({ph})', ids)
            c.execute(f'DELETE FROM interacoes WHERE empresa_id IN ({ph})', ids)
            c.execute(f'DELETE FROM contatos WHERE empresa_id IN ({ph})', ids)
            c.execute(f'DELETE FROM empresas WHERE id IN ({ph})', ids)
            conn.commit()
            conn.close()
            return jsonify({'ok': True, 'msg': f'{len(ids)} leads excluídos'})
        elif action == 'status' and data.get('status'):
            new_st = data['status']
            for lid in ids:
                c.execute('SELECT status FROM empresas WHERE id = %s', (lid,))
                old = c.fetchone()
                if old and old['status'] != new_st:
                    c.execute("""INSERT INTO atividades (empresa_id, tipo, descricao, dados)
                                 VALUES (%s, 'status_change', %s, %s)""",
                              (lid, f'{old["status"]} → {new_st}',
                               json.dumps({'de': old['status'], 'para': new_st})))
            c.execute(f'UPDATE empresas SET status = %s WHERE id IN ({ph})',
                      [new_st] + ids)
            conn.commit()
            conn.close()
            return jsonify({'ok': True, 'msg': f'{len(ids)} leads → {new_st}'})
        else:
            conn.close()
            return jsonify({'error': 'action inválida'}), 400
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# --- Email em massa ---

_SMTP_EXACT = {
    'gmail.com': ('smtp.gmail.com', 587),
    'googlemail.com': ('smtp.gmail.com', 587),
    'yahoo.com': ('smtp.mail.yahoo.com', 587),
    'yahoo.com.br': ('smtp.mail.yahoo.com', 587),
    'uol.com.br': ('smtps.uol.com.br', 587),
    'bol.com.br': ('smtps.bol.com.br', 587),
    'terra.com.br': ('smtp.terra.com.br', 587),
    'ig.com.br': ('smtp.ig.com.br', 587),
    'zoho.com': ('smtp.zoho.com', 587),
}
_SMTP_MICROSOFT = ('outlook', 'hotmail', 'live', 'msn')

def _detect_smtp(email: str) -> tuple:
    domain = email.rsplit('@', 1)[-1].lower() if '@' in email else ''
    if domain in _SMTP_EXACT:
        return _SMTP_EXACT[domain]
    base = domain.split('.')[0]
    if base in _SMTP_MICROSOFT:
        return ('smtp-mail.outlook.com', 587)
    if 'google' in domain:
        return ('smtp.gmail.com', 587)
    return (f'smtp.{domain}', 587)


def _status_worker_receita():
    """O worker que enriquece com a Receita deu sinal de vida?

    Ele roda no PC do operador (a base do Brasil inteiro nao cabe no Neon
    de forma economica). Se parar, ninguem percebe — os leads so deixam
    silenciosamente de ganhar CNPJ e decisor. Daí o aviso na tela.
    """
    try:
        with _conn() as conn:
            with conn.cursor() as c:
                c.execute("SELECT to_regclass('public.worker_receita') t")
                if not c.fetchone()['t']:
                    return {'ativo': False, 'nunca_rodou': True}
                c.execute("""SELECT ultima_execucao, leads_processados,
                                    leads_enriquecidos, indice_linhas, detalhe,
                                    EXTRACT(EPOCH FROM (NOW() - ultima_execucao))/3600 AS horas
                             FROM public.worker_receita WHERE id = 1""")
                r = c.fetchone()
        if not r or not r['ultima_execucao']:
            return {'ativo': False, 'nunca_rodou': True}
        horas = float(r['horas'] or 0)
        return {
            'ativo': horas < 6,            # roda a cada 15 min; 6h é folga
            'nunca_rodou': False,
            'horas': int(horas),
            'processados': r['leads_processados'] or 0,
            'enriquecidos': r['leads_enriquecidos'] or 0,
            'indice_linhas': r['indice_linhas'] or 0,
            'erro': (r['detalhe'] or '')[:200],
        }
    except Exception:
        logger.exception('falha ao ler status do worker')
        return {'ativo': False, 'nunca_rodou': True}


def _get_email_config(schema: str) -> dict:
    """Config de envio. Ordem: OAuth > domínio próprio > SMTP > global."""
    cfg = get_bot_config(schema) if schema else {}
    user = get_current_user() or {}
    client_email = cfg.get('email_remetente') or ''
    client_password = cfg.get('smtp_password') or ''
    client_resend = cfg.get('resend_api_key') or ''
    nome_remetente = (cfg.get('email_remetente_nome')
                      or cfg.get('empresa_nome') or '')

    # 1. Unipile — caixa do próprio cliente, conectada pelo assistente
    if cfg.get('unipile_account_id') and _unipile_ativo():
        return {
            'sender_email': cfg.get('unipile_email') or client_email,
            'sender_name': nome_remetente,
            'reply_to': '',
            'smtp_host': '', 'smtp_port': 587, 'smtp_user': '',
            'smtp_password': '', 'resend_api_key': '',
            'oauth_provider': '', 'oauth_refresh_token': '',
            'unipile_account_id': cfg.get('unipile_account_id'),
            'compartilhado': False,
        }

    # 2. OAuth próprio (Gmail/Outlook), se as credenciais existirem
    provider = cfg.get('oauth_provider') or ''
    refresh = cfg.get('oauth_refresh_token') or ''
    oauth_email = cfg.get('oauth_email') or ''
    if provider and refresh and oauth_email:
        return {
            'sender_email': oauth_email,
            'sender_name': nome_remetente,
            'reply_to': '',
            'smtp_host': '', 'smtp_port': 587, 'smtp_user': '',
            'smtp_password': '', 'resend_api_key': '',
            'oauth_provider': provider, 'oauth_refresh_token': refresh,
            'compartilhado': False,
        }

    # 2. Domínio próprio verificado — envia pela Resend com o domínio do cliente
    dominio = cfg.get('dominio_proprio') or ''
    if dominio and cfg.get('dominio_verificado'):
        remetente = client_email
        if not remetente.endswith('@' + dominio):
            remetente = f'contato@{dominio}'
        return {
            'sender_email': remetente,
            'sender_name': nome_remetente,
            'reply_to': client_email if client_email != remetente else '',
            'smtp_host': '', 'smtp_port': 587, 'smtp_user': '',
            'smtp_password': '',
            'resend_api_key': os.environ.get('RESEND_API_KEY', '') or '',
            'oauth_provider': '', 'oauth_refresh_token': '',
            'compartilhado': False,
        }

    # 3. SMTP do cliente — só se o teste passou. Muitos hosts (Railway
    # incluso) bloqueiam saída SMTP; sem essa trava as campanhas
    # falhariam silenciosamente em vez de cair no remetente global.
    has_client_smtp = bool(client_email and client_password
                           and cfg.get('smtp_verificado'))
    if has_client_smtp:
        smtp_host, smtp_port = _detect_smtp(client_email)
        return {
            'sender_email': client_email,
            'sender_name': (cfg.get('email_remetente_nome') or
                            cfg.get('empresa_nome') or ''),
            'reply_to': '',
            'smtp_host': cfg.get('smtp_host') or smtp_host,
            'smtp_port': cfg.get('smtp_port') or smtp_port,
            'smtp_user': client_email,
            'smtp_password': client_password,
            'resend_api_key': '',
        }
    if client_resend and client_email:
        return {
            'sender_email': client_email,
            'sender_name': (cfg.get('email_remetente_nome') or
                            cfg.get('empresa_nome') or ''),
            'reply_to': '',
            'smtp_host': '', 'smtp_port': 587, 'smtp_user': '', 'smtp_password': '',
            'resend_api_key': client_resend,
        }
    return _email_config_global(
        nome_remetente, client_email or user.get('email') or '')


# =============================================================================
# ENVIO PELO EMAIL DO PROPRIO CLIENTE — OAuth (HTTPS, nao bloqueado) e dominio
# =============================================================================

_OAUTH = {
    'google': {
        'nome': 'Gmail',
        'client_id': os.environ.get('GOOGLE_CLIENT_ID', ''),
        'client_secret': os.environ.get('GOOGLE_CLIENT_SECRET', ''),
        'auth': 'https://accounts.google.com/o/oauth2/v2/auth',
        'token': 'https://oauth2.googleapis.com/token',
        'scope': ('https://www.googleapis.com/auth/gmail.send openid email'),
        'extra': {'access_type': 'offline', 'prompt': 'consent'},
    },
    'microsoft': {
        'nome': 'Outlook',
        'client_id': os.environ.get('MS_CLIENT_ID', ''),
        'client_secret': os.environ.get('MS_CLIENT_SECRET', ''),
        'auth': ('https://login.microsoftonline.com/common/oauth2/v2.0/'
                 'authorize'),
        'token': ('https://login.microsoftonline.com/common/oauth2/v2.0/'
                  'token'),
        'scope': 'offline_access Mail.Send User.Read',
        'extra': {'prompt': 'consent'},
    },
}


def _oauth_ativo(provider):
    p = _OAUTH.get(provider) or {}
    return bool(p.get('client_id') and p.get('client_secret'))


def _oauth_redirect_uri(provider):
    base = os.environ.get('BASE_URL', '').rstrip('/')
    if not base:
        base = request.host_url.rstrip('/').replace('http://', 'https://')
    return f'{base}/oauth/{provider}/callback'


def _oauth_troca_token(provider, dados):
    """Troca code/refresh_token por tokens. Devolve dict ou None."""
    p = _OAUTH.get(provider)
    if not p:
        return None
    try:
        import requests as http
        payload = dict(dados)
        payload.update({'client_id': p['client_id'],
                        'client_secret': p['client_secret']})
        r = http.post(p['token'], data=payload, timeout=15)
        if r.status_code != 200:
            logger.error('OAuth %s token %s: %s', provider, r.status_code,
                         r.text[:300])
            return None
        return r.json()
    except Exception:
        logger.exception('OAuth %s falha na troca de token', provider)
        return None


def _oauth_access_token(provider, refresh_token):
    """Access token novo a partir do refresh token."""
    d = _oauth_troca_token(provider, {
        'refresh_token': refresh_token, 'grant_type': 'refresh_token'})
    return (d or {}).get('access_token', '')


def _oauth_identidade(provider, access_token):
    """Descobre o email da conta autorizada."""
    try:
        import requests as http
        h = {'Authorization': f'Bearer {access_token}'}
        if provider == 'google':
            r = http.get('https://www.googleapis.com/oauth2/v2/userinfo',
                         headers=h, timeout=15)
            return (r.json() or {}).get('email', '') if r.ok else ''
        r = http.get('https://graph.microsoft.com/v1.0/me', headers=h,
                     timeout=15)
        if not r.ok:
            return ''
        j = r.json() or {}
        return j.get('mail') or j.get('userPrincipalName') or ''
    except Exception:
        logger.exception('OAuth %s falha ao ler identidade', provider)
        return ''


@app.route('/oauth/<provider>/start')
@login_required
def oauth_start(provider):
    if not _oauth_ativo(provider):
        return redirect('/configurar?email_erro=indisponivel')
    state = secrets.token_urlsafe(24)
    session['oauth_state'] = state
    session['oauth_provider'] = provider
    p = _OAUTH[provider]
    params = {
        'client_id': p['client_id'],
        'redirect_uri': _oauth_redirect_uri(provider),
        'response_type': 'code',
        'scope': p['scope'],
        'state': state,
    }
    params.update(p.get('extra') or {})
    from urllib.parse import urlencode
    return redirect(f"{p['auth']}?{urlencode(params)}")


@app.route('/oauth/<provider>/callback')
@login_required
def oauth_callback(provider):
    esperado = session.pop('oauth_state', None)
    session.pop('oauth_provider', None)
    recebido = request.args.get('state', '')
    if not esperado or not recebido or not _igual(
            esperado, recebido):
        return redirect('/configurar?email_erro=state')
    if request.args.get('error') or not request.args.get('code'):
        return redirect('/configurar?email_erro=negado')
    if not _oauth_ativo(provider):
        return redirect('/configurar?email_erro=indisponivel')

    tok = _oauth_troca_token(provider, {
        'code': request.args['code'],
        'grant_type': 'authorization_code',
        'redirect_uri': _oauth_redirect_uri(provider)})
    refresh = (tok or {}).get('refresh_token', '')
    access = (tok or {}).get('access_token', '')
    if not refresh:
        # sem refresh_token nao da pra enviar depois que o access expira
        return redirect('/configurar?email_erro=sem_refresh')

    email_conta = _oauth_identidade(provider, access)
    if not email_conta:
        return redirect('/configurar?email_erro=identidade')

    schema = _get_schema()
    try:
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute(
                    """UPDATE bot_config SET email_metodo=%s,
                       oauth_provider=%s, oauth_refresh_token=%s,
                       oauth_email=%s, atualizado_em=NOW()""",
                    (provider, provider, _encrypt_field(refresh),
                     email_conta))
            conn.commit()
    except Exception:
        logger.exception('falha ao salvar OAuth')
        return redirect('/configurar?email_erro=salvar')
    return redirect('/configurar?email_ok=' + provider)


@app.route('/api/<bot>/config/email/desconectar', methods=['POST'])
@login_required
def api_email_desconectar(bot):
    schema = _get_schema()
    try:
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute("""UPDATE bot_config SET email_metodo='global',
                             oauth_provider=NULL, oauth_refresh_token=NULL,
                             oauth_email=NULL, unipile_account_id=NULL,
                             unipile_email=NULL, atualizado_em=NOW()""")
            conn.commit()
        return jsonify({'ok': True})
    except Exception:
        logger.exception('falha ao desconectar email')
        return jsonify({'ok': False, 'error': 'Erro interno'}), 500


def _send_oauth(provider, refresh_token, sender_email, sender_name,
                to_email, subject, html, reply_to=''):
    """Envia pela API do Gmail/Graph — HTTPS, nao sofre bloqueio de SMTP."""
    import base64
    from email.mime.text import MIMEText
    access = _oauth_access_token(provider, refresh_token)
    if not access:
        logger.error('OAuth %s: nao consegui access token', provider)
        return False
    try:
        import requests as http
        if provider == 'google':
            msg = MIMEText(html, 'html', 'utf-8')
            msg['To'] = to_email
            msg['From'] = (f'{sender_name} <{sender_email}>' if sender_name
                           else sender_email)
            msg['Subject'] = subject
            if reply_to:
                msg['Reply-To'] = reply_to
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            r = http.post(
                'https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
                headers={'Authorization': f'Bearer {access}'},
                json={'raw': raw}, timeout=20)
        else:
            corpo = {
                'message': {
                    'subject': subject,
                    'body': {'contentType': 'HTML', 'content': html},
                    'toRecipients': [
                        {'emailAddress': {'address': to_email}}],
                },
                'saveToSentItems': True,
            }
            if reply_to:
                corpo['message']['replyTo'] = [
                    {'emailAddress': {'address': reply_to}}]
            r = http.post('https://graph.microsoft.com/v1.0/me/sendMail',
                          headers={'Authorization': f'Bearer {access}'},
                          json=corpo, timeout=20)
        if r.status_code in (200, 201, 202):
            logger.info('OAuth %s OK -> %s', provider, to_email)
            return True
        logger.error('OAuth %s erro %s: %s', provider, r.status_code,
                     r.text[:300])
    except Exception:
        logger.exception('OAuth %s falha no envio', provider)
    return False


# ── Dominio proprio via Resend ────────────────────────────────────────────

def _resend_admin():
    return os.environ.get('RESEND_API_KEY', '')


# =============================================================================
# UNIPILE — o cliente conecta a caixa dele por um assistente hospedado.
# Cobre Google, Microsoft e IMAP (Hostinger, Locaweb, servidor proprio) sem
# exigir app OAuth nosso e sem depender de porta SMTP, que o Railway bloqueia.
# =============================================================================

_UNIPILE_KEY = os.environ.get('UNIPILE_API_KEY', '').strip()


def _normalizar_dsn(valor):
    """Reduz o DSN a esquema://host:porta.

    O painel mostra o host sem esquema (api16.unipile.com:14622) e a
    documentacao mostra URLs completas, entao o valor colado costuma vir
    com caminho junto — o que gerava /api/v1/accounts/api/v1/hosted/...
    """
    valor = (valor or '').strip().rstrip('/')
    if not valor:
        return ''
    if '//' not in valor:
        valor = 'https://' + valor
    p = _urlparse(valor)
    if not p.netloc:
        return ''
    return f'{p.scheme or "https"}://{p.netloc}'


# a Unipile da um host proprio por conta, ex: https://api16.unipile.com:14622
_UNIPILE_DSN = _normalizar_dsn(os.environ.get('UNIPILE_DSN', ''))


def _unipile_ativo():
    return bool(_UNIPILE_KEY and _UNIPILE_DSN)


def _unipile(metodo, caminho, **kw):
    """Chamada à API da Unipile. Devolve (json, erro)."""
    if not _unipile_ativo():
        return None, 'Envio pelo seu email ainda não está disponível'
    try:
        import requests as http
        r = http.request(
            metodo, f'{_UNIPILE_DSN}/api/v1{caminho}',
            headers={'X-API-KEY': _UNIPILE_KEY,
                     'accept': 'application/json'},
            timeout=25, **kw)
        try:
            corpo = r.json() if r.content else {}
        except ValueError:
            corpo = {}
        if r.status_code in (200, 201, 202):
            return corpo, None
        # A mensagem deles muda de formato por endpoint; sem varrer as
        # chaves o erro virava só "erro 400" e não dava para agir.
        detalhe = ''
        if isinstance(corpo, dict):
            for chave in ('detail', 'message', 'title', 'error',
                          'error_description', 'type'):
                v = corpo.get(chave)
                if isinstance(v, str) and v.strip():
                    detalhe = v.strip()
                    break
            if not detalhe and corpo:
                detalhe = json.dumps(corpo)[:200]
        if not detalhe:
            detalhe = (r.text or '')[:200]
        logger.error('Unipile %s %s -> %s | %s', metodo, caminho,
                     r.status_code, str(corpo or r.text)[:500])
        return None, f'{r.status_code}: {detalhe or "sem detalhe"}'
    except Exception:
        logger.exception('Unipile %s %s falhou', metodo, caminho)
        return None, 'Não consegui falar com o serviço de email'


def _unipile_enviar(account_id, remetente_nome, to_email, to_nome,
                    assunto, html, reply_to=''):
    """Envia pela caixa do proprio cliente."""
    payload = {
        'account_id': account_id,
        'to': [{'identifier': to_email,
                'display_name': to_nome or to_email}],
        'subject': assunto,
        'body': html,
    }
    if reply_to:
        payload['reply_to'] = reply_to
    _, erro = _unipile('POST', '/emails', json=payload)
    if erro:
        logger.error('Unipile: falha ao enviar para %s: %s', to_email, erro)
        return False
    logger.info('Unipile OK -> %s', to_email)
    return True


@app.route('/api/<bot>/config/email/conectar', methods=['POST'])
@login_required
@limiter.limit("10 per minute")
def api_unipile_conectar(bot):
    """Gera o link do assistente da Unipile para este cliente."""
    schema = _get_schema()
    if not _unipile_ativo():
        return jsonify({'ok': False,
                        'error': 'Conexão de email indisponível'}), 503
    base = os.environ.get('BASE_URL', '').rstrip('/') or \
        request.host_url.rstrip('/').replace('http://', 'https://')
    # a doc usa milissegundos (2024-12-22T12:00:00.701Z); o isoformat do
    # Python devolve microssegundos e o parser deles recusa
    expira = (_dt.datetime.now(_dt.timezone.utc)
              + _dt.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%S.') \
        + f'{_dt.datetime.now(_dt.timezone.utc).microsecond // 1000:03d}Z'
    payload = {
        'type': 'create',
        # o enum da API e GOOGLE|OUTLOOK|MAIL (nao MICROSOFT|IMAP, que a
        # doc em prosa cita); '*:MAILING' cobre todos os de email de uma vez
        'providers': '*:MAILING',
        'api_url': _UNIPILE_DSN,
        'expiresOn': expira,
        # volta no webhook; assinado para ninguém trocar a conta de outro cliente
        'name': _nome_unipile(schema),
        'notify_url': f'{base}/webhook/unipile',
        'success_redirect_url': f'{base}/configurar?email_ok=conectado',
        'failure_redirect_url': f'{base}/configurar?email_erro=negado',
        'bypass_success_screen': True,      # volta direto pro app
        'single_use': True,                 # link so serve pra este cliente
    }
    logger.info('Unipile link payload: %s', json.dumps(payload))
    corpo, erro = _unipile('POST', '/hosted/accounts/link', json=payload)
    if erro:
        return jsonify({'ok': False, 'error': erro}), 502
    return jsonify({'ok': True, 'url': (corpo or {}).get('url')})


def _nome_unipile(schema, agora=None):
    """'<schema>:<expira>:<assinatura>': o webhook só confia no schema se a
    assinatura (HMAC com a SECRET_KEY) bater e o link não tiver vencido.
    Antes ia o schema puro, e qualquer um podia trocar a conta de e-mail de
    outro cliente com um POST (QA-SEC-001)."""
    expira = int((agora or time.time()) + 2 * 3600)
    assinatura = _hmac.new(str(app.secret_key).encode(), f'unipile:{schema}:{expira}'.encode(),
                           'sha256').hexdigest()[:24]
    return f'{schema}:{expira}:{assinatura}'


def _schema_do_nome_unipile(nome, agora=None):
    partes = (nome or '').strip().split(':')
    if len(partes) != 3 or not partes[1].isdigit() or int(partes[1]) < (agora or time.time()):
        return None
    schema, expira, assinatura = partes
    esperado = _hmac.new(str(app.secret_key).encode(), f'unipile:{schema}:{expira}'.encode(),
                         'sha256').hexdigest()[:24]
    return schema if _igual(assinatura, esperado) and _safe_sql_name(schema) else None


@app.route('/webhook/unipile', methods=['POST'])
@limiter.limit("60 per minute")
def webhook_unipile():
    """Avisa qual conta foi conectada. O campo name traz o schema, assinado."""
    data = request.get_json(silent=True) or {}
    account_id = (data.get('account_id') or '').strip()
    status = (data.get('status') or '').upper()
    if status != 'CREATION_SUCCESS' or not account_id:
        logger.info('Unipile webhook ignorado: %s', str(data)[:200])
        return jsonify({'ok': True})
    schema = _schema_do_nome_unipile(data.get('name'))
    if not schema:
        logger.warning('Unipile webhook recusado: name sem assinatura válida')
        return jsonify({'error': 'invalid name'}), 403
    email_conta = ''
    corpo, _ = _unipile('GET', f'/accounts/{account_id}')
    if isinstance(corpo, dict):
        email_conta = (corpo.get('name') or corpo.get('username')
                       or (corpo.get('connection_params') or {}).get('mail')
                       or '')
    try:
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute("""UPDATE bot_config SET unipile_account_id=%s,
                             unipile_email=%s, email_metodo='unipile',
                             atualizado_em=NOW()""",
                          (account_id, email_conta or None))
            conn.commit()
        logger.info('Unipile: conta %s ligada ao schema %s', account_id,
                    schema)
    except Exception:
        logger.exception('Unipile: falha ao gravar conta')
    return jsonify({'ok': True})


_PROVEDOR_PESSOAL = {
    'gmail.com': 'google', 'googlemail.com': 'google',
    'outlook.com': 'microsoft', 'hotmail.com': 'microsoft',
    'live.com': 'microsoft', 'msn.com': 'microsoft',
    'yahoo.com': 'outro', 'yahoo.com.br': 'outro',
    'uol.com.br': 'outro', 'bol.com.br': 'outro', 'terra.com.br': 'outro',
    'ig.com.br': 'outro', 'globo.com': 'outro', 'icloud.com': 'outro',
}


@lru_cache(maxsize=512)
def _mx_provider(dominio):
    """Onde o email desse domínio está hospedado, pelo MX.

    Metade dos domínios de empresa no Brasil usa Microsoft 365 ou Google
    Workspace. Nesses casos o OAuth envia do endereço real do cliente sem
    tocar em DNS — sem essa checagem eles cairiam no caminho de SPF/DKIM
    à toa. Consulta por DNS-over-HTTPS porque UDP/53 costuma ser bloqueado.
    """
    try:
        import requests as http
        r = http.get('https://cloudflare-dns.com/dns-query',
                     params={'name': dominio, 'type': 'MX'},
                     headers={'Accept': 'application/dns-json'}, timeout=8)
        if not r.ok:
            return ''
        alvos = ' '.join(a.get('data', '').lower()
                         for a in (r.json().get('Answer') or []))
        if 'google' in alvos or 'googlemail' in alvos:
            return 'google'
        if 'outlook' in alvos or 'microsoft' in alvos:
            return 'microsoft'
    except Exception:
        logger.info('MX de %s indisponivel', dominio)
    return ''


def _classificar_email(email):
    """Descobre sozinho qual caminho de envio serve para este endereço."""
    dominio = email.rsplit('@', 1)[-1].lower().strip() if '@' in email else ''
    if not dominio:
        return {'tipo': 'invalido', 'dominio': ''}
    if dominio in _PROVEDOR_PESSOAL:
        prov = _PROVEDOR_PESSOAL[dominio]
    else:
        base = dominio.split('.')[0]
        if base in _SMTP_MICROSOFT:
            prov = 'microsoft'
        elif 'google' in dominio:
            prov = 'google'
        else:
            # domínio da empresa: se o email dele mora no Google/Microsoft,
            # OAuth resolve sem DNS nenhum
            prov = _mx_provider(dominio)
    if prov in ('google', 'microsoft'):
        return {'tipo': 'oauth', 'provider': prov, 'dominio': dominio,
                'empresarial': dominio not in _PROVEDOR_PESSOAL,
                'disponivel': _oauth_ativo(prov)}
    if prov == 'outro':
        # provedor pessoal sem OAuth nosso — só resta o remetente global
        return {'tipo': 'pessoal', 'dominio': dominio}
    return {'tipo': 'dominio', 'dominio': dominio}


def _resend_criar_dominio(dominio):
    """Registra o domínio na Resend. Devolve (id, registros, erro)."""
    key = _resend_admin()
    if not key:
        return None, [], 'indisponivel'
    try:
        import requests as http
        h = {'Authorization': f'Bearer {key}'}
        r = http.post('https://api.resend.com/domains', headers=h,
                      json={'name': dominio}, timeout=20)
        j = r.json() if r.content else {}
        if r.status_code in (200, 201):
            return j.get('id'), j.get('records') or [], None
        # já cadastrado antes: recupera em vez de falhar
        lst = http.get('https://api.resend.com/domains', headers=h, timeout=20)
        for d in (lst.json() or {}).get('data', []) if lst.ok else []:
            if d.get('name') == dominio:
                det = http.get(f"https://api.resend.com/domains/{d['id']}",
                               headers=h, timeout=20)
                dj = det.json() if det.ok else {}
                return d['id'], dj.get('records') or [], None
        return None, [], (j.get('message') or 'falha ao registrar')
    except Exception:
        logger.exception('resend: erro ao criar dominio')
        return None, [], 'erro interno'


@app.route('/api/<bot>/config/email/auto', methods=['POST'])
@login_required
@limiter.limit("10 per minute")
def api_email_auto(bot):
    """Cliente informa nome + email; o resto é decidido aqui."""
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    nome = (data.get('nome') or '').strip()[:120]
    email = (data.get('email') or '').strip().lower()
    if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[a-z]{2,}', email or ''):
        return jsonify({'ok': False, 'error': 'Informe um email válido'}), 400

    info = _classificar_email(email)
    dom_id, registros, erro_dom = None, [], None
    if info['tipo'] == 'dominio':
        dom_id, registros, erro_dom = _resend_criar_dominio(info['dominio'])

    try:
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute("""UPDATE bot_config SET email_remetente=%s,
                             email_remetente_nome=%s, atualizado_em=NOW()""",
                          (email, nome or None))
                if dom_id:
                    c.execute("""UPDATE bot_config SET dominio_proprio=%s,
                                 dominio_id=%s""", (info['dominio'], dom_id))
            conn.commit()
    except Exception:
        logger.exception('falha ao salvar email do remetente')
        return jsonify({'ok': False, 'error': 'Erro interno'}), 500

    resp = {'ok': True, 'tipo': info['tipo'], 'dominio': info['dominio'],
            'registros': registros}
    if info['tipo'] == 'oauth':
        resp['provider'] = info['provider']
        resp['disponivel'] = info['disponivel']
        resp['empresarial'] = info.get('empresarial', False)
    if erro_dom:
        resp['aviso_dominio'] = erro_dom
    return jsonify(resp)


@app.route('/api/<bot>/config/dominio', methods=['POST'])
@login_required
@limiter.limit("5 per minute")
def api_dominio_criar(bot):
    """Registra o dominio do cliente na Resend e devolve os registros DNS."""
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    dominio = (data.get('dominio') or '').strip().lower()
    dominio = re.sub(r'^https?://', '', dominio).strip('/')
    dominio = dominio.split('/')[0]
    if not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', dominio or ''):
        return jsonify({'ok': False, 'error': 'Domínio inválido'}), 400
    key = _resend_admin()
    if not key:
        return jsonify({'ok': False,
                        'error': 'Envio por domínio indisponível'}), 503
    try:
        import requests as http
        r = http.post('https://api.resend.com/domains',
                      headers={'Authorization': f'Bearer {key}'},
                      json={'name': dominio}, timeout=20)
        j = r.json() if r.content else {}
        if r.status_code not in (200, 201):
            return jsonify({'ok': False, 'error':
                            j.get('message') or 'Falha ao registrar domínio'
                            }), 400
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute("""UPDATE bot_config SET dominio_proprio=%s,
                             dominio_id=%s, dominio_verificado=FALSE,
                             atualizado_em=NOW()""", (dominio, j.get('id')))
            conn.commit()
        return jsonify({'ok': True, 'dominio': dominio,
                        'registros': j.get('records') or []})
    except Exception:
        logger.exception('falha ao criar dominio')
        return jsonify({'ok': False, 'error': 'Erro interno'}), 500


@app.route('/api/<bot>/config/dominio/verificar', methods=['POST'])
@login_required
@limiter.limit("10 per minute")
def api_dominio_verificar(bot):
    """Pede verificacao do DNS e grava o resultado."""
    schema = _get_schema()
    cfg = get_bot_config(schema) or {}
    dom_id = cfg.get('dominio_id')
    key = _resend_admin()
    if not dom_id or not key:
        return jsonify({'ok': False,
                        'error': 'Cadastre o domínio primeiro'}), 400
    try:
        import requests as http
        h = {'Authorization': f'Bearer {key}'}
        http.post(f'https://api.resend.com/domains/{dom_id}/verify',
                  headers=h, timeout=20)
        r = http.get(f'https://api.resend.com/domains/{dom_id}', headers=h,
                     timeout=20)
        j = r.json() if r.content else {}
        verificado = (j.get('status') == 'verified')
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute("""UPDATE bot_config SET dominio_verificado=%s,
                             email_metodo=CASE WHEN %s THEN 'dominio'
                             ELSE email_metodo END, atualizado_em=NOW()""",
                          (verificado, verificado))
            conn.commit()
        return jsonify({'ok': True, 'verificado': verificado,
                        'status': j.get('status'),
                        'registros': j.get('records') or []})
    except Exception:
        logger.exception('falha ao verificar dominio')
        return jsonify({'ok': False, 'error': 'Erro interno'}), 500


def _send_email(ecfg, to_email, to_name, subject, html):
    """Envia pela caixa do cliente (Unipile/OAuth), Resend ou SMTP."""
    if not email_valido(to_email):
        # Leads antigos guardam e-mail de plataforma (press@google.com):
        # disparar para eles queima a reputação do remetente do cliente
        logger.info('envio recusado: e-mail inválido para prospecção (%s)',
                    (to_email or '')[:60])
        return False
    conta_unipile = ecfg.get('unipile_account_id', '')
    if conta_unipile:
        if _unipile_enviar(conta_unipile, ecfg.get('sender_name', ''),
                           to_email, to_name, subject, html,
                           ecfg.get('reply_to', '')):
            return True
        logger.warning('Unipile falhou, caindo para o remetente global')
        ecfg = _email_config_global(ecfg.get('sender_name', ''),
                                    ecfg.get('sender_email', ''))

    provider = ecfg.get('oauth_provider', '')
    refresh = ecfg.get('oauth_refresh_token', '')
    if provider and refresh:
        ok = _send_oauth(provider, refresh, ecfg.get('sender_email', ''),
                         ecfg.get('sender_name', ''), to_email, subject,
                         html, ecfg.get('reply_to', ''))
        if ok:
            return True
        logger.warning('OAuth falhou, caindo para o remetente global')
        ecfg = dict(ecfg, **_email_config_global(ecfg.get('sender_name', ''),
                                                 ecfg.get('sender_email', '')))
    return _send_email_classico(ecfg, to_email, to_name, subject, html)


# Teto diário por cliente no remetente COMPARTILHADO. Todos os clientes sem
# domínio/OAuth próprio dividem a reputação de um mesmo domínio — sem teto,
# um cliente sozinho manda o email de todos os outros para o spam.
LIMITE_DIARIO_COMPARTILHADO = {
    'trial': 30, 'starter': 150, 'pro': 400, 'enterprise': 800,
}


def _emails_hoje(schema):
    """Quantos emails este cliente já disparou hoje."""
    try:
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute('SELECT COUNT(*) AS n FROM empresas '
                          'WHERE email_enviado::date = CURRENT_DATE')
                row = c.fetchone()
                return (row['n'] if row else 0) or 0
    except Exception:
        logger.exception('falha ao contar envios do dia')
        return 0


def _email_config_global(sender_name='', reply_to=''):
    """Remetente do TurboVenda, com resposta indo pro email do cliente."""
    return {
        'compartilhado': True,
        'sender_email': os.environ.get('EMAIL_FROM',
                                       'contato@turbovenda.com.br'),
        'sender_name': sender_name,
        'reply_to': reply_to,
        'smtp_host': '', 'smtp_port': 587, 'smtp_user': '',
        'smtp_password': '',
        'resend_api_key': os.environ.get('RESEND_API_KEY', '') or '',
        'oauth_provider': '', 'oauth_refresh_token': '',
    }


def _send_email_classico(ecfg, to_email, to_name, subject, html):
    """Envia via Resend API (prioridade) ou SMTP direto."""
    sender_email = ecfg.get('sender_email', '')
    sender_name = ecfg.get('sender_name', '')
    logger.info(f'to={to_email} from={sender_email}')
    if not sender_email:
        return False

    # Opção 1: Resend API (prioridade — SMTP bloqueado no Railway)
    resend_key = ecfg.get('resend_api_key', '')
    if resend_key:
        try:
            import requests as http
            payload = {'from': f'{sender_name} <{sender_email}>',
                       'to': [to_email],
                       'subject': subject,
                       'html': html}
            reply_to = ecfg.get('reply_to', '')
            if reply_to:
                payload['reply_to'] = [reply_to]
            r = http.post('https://api.resend.com/emails',
                          headers={'Authorization': f'Bearer {resend_key}',
                                   'Content-Type': 'application/json'},
                          json=payload,
                          timeout=15)
            if r.status_code in (200, 201):
                logger.info(f'Resend OK enviado para {to_email}')
                return True
            else:
                logger.error(f'Resend erro {r.status_code}: {r.text}')
        except Exception as e:
            logger.error(f'Resend erro: {e}')

    # Opção 2: SMTP direto (fallback — funciona fora do Railway)
    smtp_host = ecfg.get('smtp_host', '')
    smtp_user = ecfg.get('smtp_user', '')
    smtp_pass = ecfg.get('smtp_password', '')
    if smtp_host and smtp_user and smtp_pass:
        try:
            import smtplib
            from email.mime.multipart import MIMEMultipart
            from email.mime.text import MIMEText
            msg = MIMEMultipart('alternative')
            msg['From'] = f'{sender_name} <{sender_email}>'
            msg['To'] = to_email
            msg['Subject'] = subject
            msg.attach(MIMEText(html, 'html', 'utf-8'))
            port = int(ecfg.get('smtp_port', 587))
            ports_to_try = [port]
            if port == 465:
                ports_to_try.append(587)
            for p in ports_to_try:
                try:
                    if p == 465:
                        import socket as _sk
                        _i = _sk.getaddrinfo(smtp_host, p, _sk.AF_INET,
                                             _sk.SOCK_STREAM)[0][4]
                        with smtplib.SMTP_SSL(_i[0], p, timeout=15) as s:
                            s._host = smtp_host
                            s.login(smtp_user, smtp_pass)
                            s.sendmail(sender_email, to_email, msg.as_string())
                    else:
                        # IPv4 explícito: ver comentário em _smtp_conectar
                        with _smtp_conectar(smtp_host, p, timeout=15) as s:
                            s.ehlo()
                            s.starttls()
                            s.login(smtp_user, smtp_pass)
                            s.sendmail(sender_email, to_email, msg.as_string())
                    logger.info(f'SMTP OK porta {p}')
                    return True
                except Exception as e:
                    logger.error(f'SMTP porta {p} erro: {e}')
                    continue
        except Exception as e:
            logger.error(f'SMTP erro geral: {e}')

    logger.error('nenhum metodo de envio disponivel')
    return False


def _template_email_cliente(schema, user):
    """(html, assunto) do e-mail avulso de /send-emails (trazido da branch
    fix/robo-ativacao-seguranca, commit 40b6e43, que nunca entrou no master).

    O master usava templates/email_pili.html — propaganda de tombadores da
    Pili Equipamentos — para QUALQUER cliente, em nome dele. Ordem agora: o
    template do próprio cliente (gerado no onboarding ou editado em
    /configurar) e, sem ele, um neutro com nome, descrição, site e
    assinatura do cliente. O da Pili só vale para a conta @pili.ind.br.
    """
    from html import escape as _esc
    user = user or {}
    if _contas.usa_template_pili(user.get('email')):
        caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               'templates', 'email_pili.html')
        with open(caminho, 'r', encoding='utf-8') as f:
            empresa_pili = (user.get('empresa_nome') or 'Pili').strip()
            return f.read(), '{{nome}}, conheça a ' + empresa_pili

    cfg = get_bot_config(schema) or {}
    empresa = (cfg.get('empresa_nome') or user.get('empresa_nome')
               or 'Nossa empresa').strip()
    assunto = ((cfg.get('email_assunto_padrao') or '').strip()
               or '{{nome}}, conheça a ' + empresa)
    tpl = (cfg.get('email_html_template') or '').strip()
    if tpl:
        return tpl, assunto

    cor_btn = cfg.get('email_cor_botao') or '#2563eb'
    website = (cfg.get('website') or user.get('website') or '').strip()
    site_url = ''
    if website:
        site_url = website if website.startswith('http') else f'https://{website}'
    site_limpo = re.sub(r'^https?://(www\.)?', '', site_url).rstrip('/')
    site_inline = ''
    rodape = []
    assinatura = (cfg.get('email_remetente_nome') or '').strip()
    if assinatura and assinatura.lower() != empresa.lower():
        rodape.append(_esc(assinatura))
    if site_url:
        rodape.append(f'<a href="{_esc(site_url)}" style="color:#6b7280;'
                      f'text-decoration:none;border-bottom:1px solid #d1d5db;">'
                      f'{_esc(site_limpo)}</a>')
        site_inline = (f' (<a href="{_esc(site_url)}" style="color:{cor_btn};'
                       f'text-decoration:none;">{_esc(site_limpo)}</a>)')
    descricao = (cfg.get('descricao') or '').strip()
    pitch = _extrair_pitch(descricao, empresa, max_chars=150) if descricao else ''
    if not pitch:
        pitch = ('Gostaria de apresentar rapidamente o nosso trabalho e '
                 'entender se faz sentido para vocês')
    html_tpl = _build_email_html(
        empresa=_esc(empresa), pitch=_esc(pitch.rstrip('.')),
        cor_header=cfg.get('email_cor_header') or '#1a2332',
        cor_btn=cor_btn, cor_texto=cfg.get('email_cor_texto') or '#ffffff',
        site_link_inline=site_inline, site_footer=' · '.join(rodape),
        site_url=_esc(site_url))
    return html_tpl, assunto


@app.route('/api/<bot>/send-emails', methods=['POST'])
@login_required
def api_send_emails(bot):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    lead_ids = data.get('ids', [])
    reenviar = data.get('reenviar', False)
    if not lead_ids:
        return jsonify({'error': 'nenhum lead selecionado'}), 400
    ecfg = _get_email_config(schema)
    has_smtp = ecfg.get('smtp_host') and ecfg.get('smtp_user')
    has_resend = bool(ecfg.get('resend_api_key'))
    if not has_smtp and not has_resend:
        return jsonify({'error': 'Email não configurado. Verifique a variável RESEND_API_KEY ou configure SMTP.'}), 400
    if not ecfg['sender_email']:
        return jsonify({'error': 'Configure seu email remetente em Configurações'}), 400

    user = get_current_user()
    try:
        tpl_html, assunto_tpl = _template_email_cliente(schema, user)
    except Exception:
        logger.exception('template de email do cliente')
        return jsonify({'error': 'Não foi possível montar o email. '
                                 'Revise o template em Configurações.'}), 400

    conn = _conn(schema)
    c = conn.cursor()
    ph = ','.join(['%s'] * len(lead_ids))
    if reenviar:
        c.execute(f"SELECT id, nome_fantasia, email FROM empresas WHERE id IN ({ph}) AND email IS NOT NULL"
                  f" AND status NOT IN ('bounce','spam')",
                  lead_ids)
    else:
        try:
            c.execute(f"SELECT id, nome_fantasia, email FROM empresas WHERE id IN ({ph}) AND email IS NOT NULL"
                      f" AND (email_enviado IS NULL)"
                      f" AND status NOT IN ('bounce','spam')",
                      lead_ids)
        except Exception:
            conn.rollback()
            c.execute(f"SELECT id, nome_fantasia, email FROM empresas WHERE id IN ({ph}) AND email IS NOT NULL"
                      f" AND status NOT IN ('bounce','spam')",
                      lead_ids)
    leads = c.fetchall()
    conn.close()
    if not leads:
        return jsonify({'error': 'Nenhum lead elegível (todos bounce/spam ou sem email)'}), 400

    # Teto só no remetente compartilhado: quem envia pelo próprio domínio
    # ou pela própria conta responde pela reputação dele, não pela de todos.
    if ecfg.get('compartilhado'):
        teto = LIMITE_DIARIO_COMPARTILHADO.get(_get_user_plano(), 30)
        ja = _emails_hoje(schema)
        se_restam = teto - ja
        if se_restam <= 0:
            return jsonify({'error':
                            f'Você já enviou {ja} emails hoje, o limite do '
                            f'remetente compartilhado. Configure o email da '
                            f'sua empresa em Configurações para enviar sem '
                            f'esse teto — ele existe para proteger a entrega '
                            f'de todos os clientes.'}), 429
        if len(leads) > se_restam:
            cortados = len(leads) - se_restam
            leads = leads[:se_restam]
        else:
            cortados = 0
    else:
        cortados = 0

    empresa_nome = user['empresa_nome'] if user else ''
    base_url = os.environ.get('BASE_URL', request.host_url.rstrip('/')).replace('http://', 'https://')
    enviados = erros = 0
    for lead in leads:
        nome = lead['nome_fantasia'] or 'empresa'
        link_agenda = _get_link_agenda(schema, lead['id'])
        track_token = _get_email_track_token(schema, lead['id'])
        track_open_url = f'{base_url}/t/{track_token}/open.png'
        track_click_url = f'{base_url}/t/{track_token}/click?url={_urlquote(link_agenda, safe="")}'
        from html import escape as _esc_html
        html = (tpl_html.replace('{{nome}}', _esc_html(nome))
                        .replace('{{DEMO_CAL_LINK}}', track_click_url)
                        .replace('{{cal_link}}', track_click_url)
                        .replace('{{link_agenda}}', track_click_url)
                        .replace('{{EMPRESA}}', _esc_html(empresa_nome))
                        .replace('{{empresa}}', _esc_html(empresa_nome)))
        html = _inject_tracking_pixel(html, track_open_url)
        assunto = (assunto_tpl.replace('{{nome}}', nome)
                              .replace('{{EMPRESA}}', empresa_nome)
                              .replace('{{empresa}}', empresa_nome))
        try:
            ok = _send_email(ecfg, lead['email'], nome, assunto, html)
            if ok:
                enviados += 1
                try:
                    conn2 = _conn(schema)
                    c2 = conn2.cursor()
                    c2.execute("""UPDATE empresas
                        SET email_enviado = NOW(),
                            status = CASE WHEN status = 'novo'
                                THEN 'contactada' ELSE status END
                        WHERE id = %s""", (lead['id'],))
                    c2.execute("""INSERT INTO atividades
                        (empresa_id, tipo, descricao)
                        VALUES (%s, 'email', 'Email enviado')""",
                        (lead['id'],))
                    conn2.commit()
                finally:
                    conn2.close()
            else:
                erros += 1
        except Exception as e:
            logger.error(f'send-emails erro lead {lead["id"]}: {e}')
            erros += 1
    resp = {'ok': True, 'enviados': enviados, 'erros': erros}
    if cortados:
        resp['aviso'] = (
            f'{cortados} lead(s) ficaram para amanhã: você atingiu o limite '
            f'diário do remetente compartilhado. Configure o email da sua '
            f'empresa em Configurações para enviar sem esse teto.')
    return jsonify(resp)


@app.route('/api/<bot>/email/campanha', methods=['POST'])
@login_required
def api_email_campanha(bot):
    ok, msg = _check_feature('email_massa')
    if not ok:
        return jsonify({'error': msg}), 403
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    assunto = data.get('assunto', '').strip()
    corpo = data.get('corpo', '').strip()
    html_template = data.get('html_template', '').strip()
    reenviar = data.get('reenviar', False)
    if not assunto:
        return jsonify({'error': 'assunto é obrigatório'}), 400
    if not corpo and not html_template:
        return jsonify({'error': 'corpo ou template HTML é obrigatório'}), 400

    ecfg = _get_email_config(schema)
    has_smtp = ecfg.get('smtp_host') and ecfg.get('smtp_user')
    has_resend = bool(ecfg.get('resend_api_key'))
    if not has_smtp and not has_resend:
        return jsonify({'error': 'Email não configurado. Verifique a variável RESEND_API_KEY ou configure SMTP.'}), 400
    if not ecfg['sender_email']:
        return jsonify({'error': 'Configure seu email remetente em Configurações'}), 400

    try:
        conn = _conn(schema)
        c = conn.cursor()
        if reenviar:
            c.execute("""SELECT id, nome_fantasia, email, segmento, cidade, estado
                         FROM empresas WHERE email IS NOT NULL AND email != ''
                         AND status NOT IN ('bounce','spam')
                         ORDER BY score DESC LIMIT 500""")
        else:
            try:
                c.execute("""SELECT id, nome_fantasia, email, segmento, cidade, estado
                             FROM empresas WHERE email IS NOT NULL AND email != ''
                             AND email_enviado IS NULL
                             AND status NOT IN ('bounce','spam')
                             ORDER BY score DESC LIMIT 500""")
            except Exception:
                conn.rollback()
                c.execute("""SELECT id, nome_fantasia, email, segmento, cidade, estado
                             FROM empresas WHERE email IS NOT NULL AND email != ''
                             AND status NOT IN ('bounce','spam')
                             ORDER BY score DESC LIMIT 500""")
        leads = c.fetchall()
        conn.close()
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500

    if not leads:
        return jsonify({'error': 'nenhum lead com email cadastrado'}), 400

    base_url = os.environ.get('BASE_URL', request.host_url.rstrip('/')).replace('http://', 'https://')
    enviados = erros = 0
    for lead in leads:
        nome = lead['nome_fantasia'] or 'empresa'
        link_agenda = _get_link_agenda(schema, lead['id'])
        track_token = _get_email_track_token(schema, lead['id'])
        track_open_url = f'{base_url}/t/{track_token}/open.png'
        track_click_url = f'{base_url}/t/{track_token}/click?url={_urlquote(link_agenda, safe="")}'
        vars_map = {
            '{{nome}}': nome,
            '{{email}}': lead['email'] or '',
            '{{segmento}}': lead.get('segmento') or '',
            '{{cidade}}': lead.get('cidade') or '',
            '{{link_agenda}}': track_click_url,
            '{{cal_link}}': track_click_url,
            '{{DEMO_CAL_LINK}}': track_click_url,
        }
        if html_template:
            html = html_template
            for k, v in vars_map.items():
                html = html.replace(k, v)
        else:
            corpo_esc = corpo.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            corpo_html = '<br>'.join(corpo_esc.split('\n'))
            for k, v in vars_map.items():
                corpo_html = corpo_html.replace(k, v)
            html = f'<div style="font-family:sans-serif;font-size:15px;line-height:1.6;color:#333">{corpo_html}</div>'
        html = _inject_tracking_pixel(html, track_open_url)

        subj = assunto
        for k, v in vars_map.items():
            subj = subj.replace(k, v)

        try:
            ok = _send_email(
                ecfg, lead['email'], nome, subj, html)
            if ok:
                enviados += 1
                try:
                    conn2 = _conn(schema)
                    c2 = conn2.cursor()
                    c2.execute(
                        "UPDATE empresas SET email_enviado = NOW(),"
                        " status = CASE WHEN status = 'novo'"
                        " THEN 'contactada' ELSE status END"
                        " WHERE id = %s", (lead['id'],))
                    c2.execute(
                        "INSERT INTO atividades "
                        "(empresa_id, tipo, descricao) "
                        "VALUES (%s, 'email', %s)",
                        (lead['id'], f'Campanha: {subj}'))
                    conn2.commit()
                finally:
                    conn2.close()
            else:
                erros += 1
        except Exception as e:
            logger.error(f'campanha erro lead {lead["id"]}: {e}')
            erros += 1
    return jsonify({'ok': True, 'enviados': enviados, 'erros': erros})


# --- Config do bot ---

@app.route('/api/<bot>/config', methods=['GET'])
@login_required
def api_get_config(bot):
    schema = _get_schema()
    cfg = get_bot_config(schema)
    # Não retorna senha do LinkedIn
    cfg.pop('linkedin_password', None)
    return jsonify(cfg)


@app.route('/api/<bot>/config/test-email', methods=['POST'])
@login_required
@limiter.limit("3 per minute")
def api_test_email(bot):
    """Testa envio de email com as configs do cliente."""
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    email = data.get('email', '').strip()
    password = data.get('password', '').strip()
    if not email or not password:
        return jsonify({'ok': False, 'error': 'Preencha email e senha'}), 400
    smtp_host, smtp_port = _detect_smtp(email)
    import smtplib
    # Sonda as portas ANTES do handshake. Se a hospedagem bloqueia, isso
    # responde em segundos em vez de gastar o timeout inteiro do SMTP e
    # estourar o limite do navegador.
    if _smtp_bloqueado(smtp_host):
        _set_smtp_verificado(schema, False)
        logger.warning('SMTP bloqueado pelo host (%s)', smtp_host)
        return jsonify({
            'ok': False, 'bloqueado': True, 'error':
            'Nosso servidor não consegue enviar direto pelo seu provedor '
            '(a hospedagem bloqueia esse tipo de conexão). Sem problema: '
            'suas campanhas saem pelo TurboVenda com o seu nome, e as '
            'respostas chegam normalmente no seu email.'}), 200
    try:
        from email.mime.text import MIMEText
        msg = MIMEText('Este é um email de teste do TurboVenda. Se você recebeu, a configuração está correta!', 'plain', 'utf-8')
        msg['From'] = f'TurboVenda Teste <{email}>'
        msg['To'] = email
        msg['Subject'] = 'TurboVenda — Teste de email OK'
        server = _smtp_conectar(smtp_host, smtp_port, timeout=8)
        server.starttls()
        server.login(email, password)
        server.sendmail(email, [email], msg.as_string())
        server.quit()
        _set_smtp_verificado(schema, True)
        return jsonify({'ok': True,
                        'msg': f'Email de teste enviado para {email}',
                        'smtp_host': smtp_host})
    except smtplib.SMTPAuthenticationError:
        _set_smtp_verificado(schema, False)
        return jsonify({'ok': False, 'bloqueado': False, 'error':
                        'Senha incorreta ou acesso não autorizado. '
                        'Para Gmail, use uma Senha de App.'}), 400
    except Exception as e:
        # A porta abre (sondamos antes), então aqui é problema de credencial
        # ou do próprio provedor — não bloqueio da hospedagem.
        _set_smtp_verificado(schema, False)
        logger.warning('SMTP %s:%s falhou: %s', smtp_host, smtp_port, e)
        return jsonify({'ok': False, 'bloqueado': False, 'error':
                        f'Não consegui enviar por {smtp_host}. '
                        f'Confira o email e a senha. ({e})'}), 400


def _set_smtp_verificado(schema, valor):
    """Marca se o SMTP do cliente foi testado com sucesso."""
    if not schema:
        return
    try:
        with _conn(schema) as conn:
            with conn.cursor() as c:
                c.execute('UPDATE bot_config SET smtp_verificado = %s',
                          (valor,))
            conn.commit()
    except Exception:
        logger.exception('falha ao gravar smtp_verificado')


def _smtp_conectar(host, port, timeout=8):
    """Conecta forçando IPv4.

    'Network is unreachable' num container costuma ser o resolver
    devolvendo AAAA sem haver rota IPv6 — o que parece bloqueio da
    hospedagem e não é. Resolvemos o A na mão e mantemos o hostname
    para o certificado do STARTTLS bater.
    """
    import smtplib
    import socket
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f'sem registro A para {host}')
    ultimo = None
    for info in infos:
        ip = info[4][0]
        try:
            s = smtplib.SMTP(ip, port, timeout=timeout)
            s._host = host  # SNI/cert usam o nome, não o IP
            return s
        except OSError as e:
            ultimo = e
    raise ultimo or OSError('falha ao conectar')


@app.route('/api/<bot>/config/smtp-diag')
@login_required
@limiter.limit("4 per minute")
def api_smtp_diag(bot):
    """Diz se o host realmente bloqueia SMTP ou se era só IPv6."""
    import socket
    host = request.args.get('host', 'smtp-mail.outlook.com')
    if not re.fullmatch(r'[a-z0-9.-]+', host.lower() or ''):
        return jsonify({'error': 'host inválido'}), 400
    out = {'host': host, 'ipv4': [], 'ipv6': [], 'portas': {}}
    for fam, chave in ((socket.AF_INET, 'ipv4'), (socket.AF_INET6, 'ipv6')):
        try:
            out[chave] = sorted({i[4][0] for i in socket.getaddrinfo(
                host, 587, fam, socket.SOCK_STREAM)})
        except Exception as e:
            out[chave] = [f'erro: {e}']
    for porta in (587, 465, 25):
        r = {}
        for fam, chave in ((socket.AF_INET, 'v4'), (socket.AF_INET6, 'v6')):
            sock = None
            try:
                infos = socket.getaddrinfo(host, porta, fam,
                                           socket.SOCK_STREAM)
                # create_connection só aceita (host, port); o sockaddr de
                # IPv6 tem 4 elementos, então conectamos pelo socket cru
                sock = socket.socket(fam, socket.SOCK_STREAM)
                sock.settimeout(4)
                sock.connect(infos[0][4])
                r[chave] = 'abriu'
            except Exception as e:
                r[chave] = f'{type(e).__name__}: {e}'
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
        out['portas'][porta] = r
    abriu_v4 = any(v.get('v4') == 'abriu' for v in out['portas'].values())
    out['veredito'] = ('SMTP funciona por IPv4 — o erro anterior era IPv6'
                       if abriu_v4 else
                       'A hospedagem bloqueia mesmo a saída SMTP')
    return jsonify(out)


def _smtp_bloqueado(host, portas=(587, 465, 25), timeout=3):
    """True se nenhuma porta SMTP abre — indica bloqueio da hospedagem."""
    import socket
    for porta in portas:
        try:
            infos = socket.getaddrinfo(host, porta, socket.AF_INET,
                                       socket.SOCK_STREAM)
            with socket.create_connection(infos[0][4], timeout):
                return False
        except OSError:
            continue
    return True


@app.route('/api/<bot>/config', methods=['POST'])
@login_required
def api_save_config(bot):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    empresa_nome = data.get('empresa_nome', '')
    website = data.get('website', '')
    descricao = data.get('descricao', '')
    termos = data.get('termos_busca') or None  # None = não alterar
    estados_atuacao = data.get('estados_atuacao') or []
    exigir_cnpj = bool(data.get('exigir_cnpj'))
    li_email = data.get('linkedin_email', '')
    li_password = data.get('linkedin_password', '')
    li_cargos = data.get('linkedin_cargos') or []
    msg_inicial = data.get('msg_inicial', '')
    email_assunto = data.get('email_assunto_padrao', '')
    email_html = data.get('email_html_template', '')
    email_remetente = data.get('email_remetente', '')
    email_remetente_nome = data.get('email_remetente_nome', '')
    email_cor_header = data.get('email_cor_header', '#1a2332')
    email_cor_botao = data.get('email_cor_botao', '#2563eb')
    email_cor_texto = data.get('email_cor_texto', '#ffffff')
    resend_api_key = data.get('resend_api_key', '')
    smtp_host = data.get('smtp_host', '')
    smtp_port = data.get('smtp_port', 587)
    smtp_user = data.get('smtp_user', '')
    smtp_password = data.get('smtp_password', '')
    serper_api_key = data.get('serper_api_key', '')
    brave_api_key = data.get('brave_api_key', '')
    google_cse_key = data.get('google_cse_key', '')
    google_cse_cx = data.get('google_cse_cx', '')

    # Validação de campos obrigatórios
    erros = []
    if not empresa_nome.strip():
        erros.append('Nome da empresa')
    if not descricao.strip():
        erros.append('Descrição do produto/serviço')
    if erros:
        return jsonify({'error': f'Preencha os campos obrigatórios: {", ".join(erros)}'}), 400

    conn = None
    try:
        logger.info(f'save_config/{schema}: Iniciando save...')
        conn = _conn(schema)
        c = conn.cursor()
        # Garantir colunas existem (schemas antigos)
        for col_stmt in [
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_remetente TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_remetente_nome TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS resend_api_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_host TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_port INTEGER DEFAULT 587",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_user TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_password TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS smtp_verificado BOOLEAN DEFAULT FALSE",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS segmentos_evitar JSONB DEFAULT '[]'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS exigir_cnpj BOOLEAN DEFAULT FALSE",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS unipile_account_id TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS unipile_email TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_metodo TEXT DEFAULT 'global'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS oauth_provider TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS oauth_refresh_token TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS oauth_email TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dominio_proprio TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dominio_id TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dominio_verificado BOOLEAN DEFAULT FALSE",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS serper_api_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS brave_api_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS google_cse_key TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS google_cse_cx TEXT",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS estados_atuacao JSONB DEFAULT '[]'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_cor_header TEXT DEFAULT '#1a2332'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_cor_botao TEXT DEFAULT '#2563eb'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS email_cor_texto TEXT DEFAULT '#ffffff'",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS horario_inicio INTEGER DEFAULT 9",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS horario_fim INTEGER DEFAULT 18",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS duracao_reuniao INTEGER DEFAULT 30",
            "ALTER TABLE bot_config ADD COLUMN IF NOT EXISTS dias_semana TEXT DEFAULT '1,2,3,4,5'",
        ]:
            try:
                c.execute(col_stmt)
            except Exception:
                conn.rollback()
        conn.commit()
        c.execute('SELECT * FROM bot_config LIMIT 1')
        exists = c.fetchone()

        # Preserva termos existentes se não enviados
        if termos is None and exists:
            old_termos = exists.get('termos_busca') or []
            if isinstance(old_termos, str):
                old_termos = json.loads(old_termos)
            termos = old_termos
        termos = termos or []

        if exists:
            sql = """UPDATE bot_config SET empresa_nome=%s, website=%s,
                         descricao=%s, termos_busca=%s, estados_atuacao=%s,
                         linkedin_email=%s,
                         linkedin_cargos=%s, msg_inicial=%s,
                         email_assunto_padrao=%s, email_html_template=%s,
                         email_remetente=%s, email_remetente_nome=%s,
                         email_cor_header=%s, email_cor_botao=%s, email_cor_texto=%s,
                         resend_api_key=%s,
                         smtp_host=%s, smtp_port=%s,
                         smtp_user=%s, smtp_password=%s,
                         exigir_cnpj=%s,
                         smtp_verificado=%s,
                         serper_api_key=%s, brave_api_key=%s,
                         google_cse_key=%s, google_cse_cx=%s,
                         atualizado_em=NOW()"""
            params = [empresa_nome, website, descricao, psycopg2.extras.Json(termos),
                      psycopg2.extras.Json(estados_atuacao),
                      li_email or None, psycopg2.extras.Json(li_cargos),
                      msg_inicial or None, email_assunto or None,
                      email_html or None,
                      email_remetente or None,
                      email_remetente_nome or None,
                      email_cor_header or '#1a2332',
                      email_cor_botao or '#2563eb',
                      email_cor_texto or '#ffffff',
                      _encrypt_field(resend_api_key) if resend_api_key else exists.get('resend_api_key'),
                      smtp_host or exists.get('smtp_host'),
                      smtp_port or exists.get('smtp_port') or 587,
                      smtp_user or exists.get('smtp_user'),
                      _encrypt_field(smtp_password) if smtp_password else exists.get('smtp_password'),
                      exigir_cnpj,
                      # trocou email ou senha -> precisa testar de novo
                      (bool(exists.get('smtp_verificado'))
                       and not smtp_password
                       and (email_remetente or None) == exists.get('email_remetente')),
                      _encrypt_field(serper_api_key) if serper_api_key else exists.get('serper_api_key'),
                      _encrypt_field(brave_api_key) if brave_api_key else exists.get('brave_api_key'),
                      _encrypt_field(google_cse_key) if google_cse_key else exists.get('google_cse_key'),
                      google_cse_cx or exists.get('google_cse_cx')]
            if li_password:
                sql += ", linkedin_password=%s"
                params.append(_encrypt_field(li_password))
            sql += " WHERE id=%s"
            params.append(exists['id'])
            c.execute(sql, params)
        else:
            c.execute("""INSERT INTO bot_config
                (empresa_nome, website, descricao, termos_busca,
                 linkedin_email, linkedin_password, linkedin_cargos,
                 msg_inicial, email_assunto_padrao, email_html_template,
                 email_remetente, email_remetente_nome, resend_api_key,
                 smtp_host, smtp_port, smtp_user, smtp_password)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                      (empresa_nome, website, descricao,
                       psycopg2.extras.Json(termos), li_email or None,
                       _encrypt_field(li_password) or None,
                       psycopg2.extras.Json(li_cargos),
                       msg_inicial or None, email_assunto or None,
                       email_html or None,
                       email_remetente or None,
                       email_remetente_nome or None,
                       _encrypt_field(resend_api_key) or None,
                       smtp_host or None, smtp_port or 587,
                       smtp_user or None,
                       _encrypt_field(smtp_password) or None))
        conn.commit()

        # Atualizar users (separado para não bloquear o save principal)
        uid = session.get('user_id')
        if uid:
            try:
                conn2 = _conn()
                c2 = conn2.cursor()
                c2.execute(
                    'UPDATE users SET empresa_nome=%s, website=%s '
                    'WHERE id=%s',
                    (empresa_nome, website, uid))
                conn2.commit()
                conn2.close()
            except Exception:
                pass

        logger.info(f'save_config/{schema}: OK - salvou {len(termos)} termos')
        _ligar_robo_primeira_vez_ao_fundo(schema)
        return jsonify({'ok': True, 'redirect': '/dashboard', 'termos': termos})
    except Exception as e:
        import traceback
        traceback.print_exc()
        logger.error(f'save_config/{schema}: {e}')
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


# =============================================================================
# GERACAO POR IA (Claude) — copy de prospeccao e ICP
# =============================================================================

_AI_KEY = (os.environ.get('ANTHROPIC_API_KEY', '')
           or os.environ.get('CLAUDE_API_KEY', '')
           or os.environ.get('ANTHROPIC_KEY', ''))
_AI_MODEL = os.environ.get('AI_MODEL', 'claude-sonnet-5')
_AI_FALLBACK = 'claude-haiku-4-5-20251001'


def _ai_json(prompt: str, max_tokens: int = 1000, modelos=None):
    """Chama Claude e devolve o JSON da resposta. None se indisponivel."""
    if not _AI_KEY:
        logger.info('IA desativada: nenhuma API key da Anthropic definida')
        return None
    modelos = modelos or ([_AI_MODEL] + ([_AI_FALLBACK]
                                         if _AI_MODEL != _AI_FALLBACK else []))
    for modelo in modelos:
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=_AI_KEY, timeout=30.0)
            # thinking desligado: o Sonnet 5 raciocina por padrão e gastava
            # o orçamento inteiro pensando (stop_reason=max_tokens, zero
            # blocos de texto), então o JSON voltava vazio e tudo caía no
            # gerador heurístico. Copy curta não precisa de raciocínio.
            kwargs = {'model': modelo, 'max_tokens': max_tokens,
                      'messages': [{'role': 'user', 'content': prompt}]}
            try:
                resp = client.messages.create(
                    thinking={'type': 'disabled'}, **kwargs)
            except TypeError:
                resp = client.messages.create(**kwargs)
            txt = ''.join(b.text for b in resp.content
                          if getattr(b, 'type', '') == 'text').strip()
            m = re.search(r'\{.*\}', txt, re.S)
            if m:
                return json.loads(m.group(0))
            logger.warning('IA (%s) nao devolveu JSON', modelo)
        except Exception as e:
            logger.warning('IA falhou (%s): %s', modelo, e)
    return None


_REGRAS_COPY = """Regras de escrita:
- Portugues do Brasil, tom profissional, direto e humano.
- Frases curtas e SEMPRE completas — nunca corte uma frase no meio.
- PROIBIDO: "revolucionario", "inovador", "solucao completa", "parceiro
  estrategico", "alavancar", "potencializar", "sinergia", "excelencia".
- Nunca invente fato que nao esteja na descricao. Sem promessa vaga.
- Se a descricao citar numero, norma ou certificacao concreta, use."""


def _ai_copy(empresa: str, descricao: str, website: str = '') -> dict:
    """Gera copy de prospeccao. Dict vazio se IA indisponivel."""
    return dict(_ai_copy_cached(empresa.strip(), descricao.strip(),
                                (website or '').strip()))


@lru_cache(maxsize=128)
def _ai_copy_cached(empresa: str, descricao: str, website: str = '') -> tuple:
    """Cache do copy — onboarding chama generate-msg e generate-email."""
    return tuple(_ai_copy_uncached(empresa, descricao, website).items())


def _ai_copy_uncached(empresa: str, descricao: str, website: str = '') -> dict:
    if not descricao.strip():
        return {}
    prompt = f"""Voce e copywriter B2B senior. Escreva copy de prospeccao fria.

EMPRESA REMETENTE: {empresa}
O QUE ELA FAZ (descricao escrita pelo proprio dono):
{descricao}
SITE: {website or 'nao informado'}

{_REGRAS_COPY}

A variavel {{{{nome}}}} e o nome da empresa QUE VAI RECEBER a mensagem.

Responda SO com este JSON, sem texto antes ou depois:
{{
  "pitch": "1 frase completa, ate 130 caracteres, dizendo o que a {empresa} faz e o ganho concreto pro cliente. NAO cite o nome da {empresa}. Nao termine com virgula.",
  "whatsapp": "WhatsApp de primeiro contato, ate 320 caracteres. Comece com 'Oi {{{{nome}}}}, tudo bem?'. Diga que voce e da {empresa}, o que ela faz, e termine perguntando se pode mostrar em 15 min. Sem link. No maximo 1 emoji.",
  "whatsapp_followup": "Follow-up curto, ate 220 caracteres, com {{{{nome}}}}. Retoma o contato anterior sem cobrar. Sem link.",
  "assunto": "Assunto de email, ate 55 caracteres, contendo {{{{nome}}}}. Especifico, sem clickbait.",
  "email_intro": "1 frase de abertura do email, vem logo apos 'Ola {{{{nome}}}},'. Ate 150 caracteres. Diz quem voce e e por que escreveu. NAO use as variaveis segmento nem cidade."
}}"""
    d = _ai_json(prompt, max_tokens=900) or {}
    out = {}
    for k in ('pitch', 'whatsapp', 'whatsapp_followup',
              'assunto', 'email_intro'):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip().rstrip(' ,;:')
    return out


def _ai_icp(empresa: str, descricao: str) -> dict:
    """Gera segmentos-alvo e cargos do ICP. Dict vazio se IA indisponivel."""
    if not descricao.strip():
        return {}
    prompt = f"""Voce e especialista em prospeccao B2B no Brasil.

EMPRESA: {empresa}
O QUE ELA VENDE:
{descricao}

Liste o ICP dela — que TIPOS DE EMPRESA ela deve prospectar como cliente.

Regras para "segmentos":
- Sao termos que aparecem no nome ou na descricao de empresas reais no Google.
- Substantivo do tipo de empresa, minusculo, SEM cidade e SEM estado.
- Bons: "construtora", "industria metalurgica", "cooperativa agricola",
  "frigorifico", "usina de acucar", "fabrica de embalagens".
- Ruins: "empresas de medio porte", "clientes do Sul", "industria em geral".
- De 8 a 14 itens, do mais provavel para o menos provavel.

Regras para "cargos": 6 a 10 cargos de quem decide a compra, sem acento.

Regras para "evitar" — CRITICO:
- Palavras que denunciam um CONCORRENTE dela, nao um cliente.
- Se a {empresa} e uma consultoria de qualidade, entao "consultoria",
  "assessoria", "certificadora", "auditoria" sao concorrentes — nunca
  clientes. Quem vende software nao prospecta software house.
- Inclua tambem o proprio ramo dela e sinonimos.
- De 4 a 10 palavras, minusculas, sem acento.

Responda SO com este JSON:
{{"segmentos": ["..."], "cargos": ["..."], "evitar": ["..."]}}"""
    d = _ai_json(prompt, max_tokens=800) or {}
    segs = [s.strip().lower() for s in (d.get('segmentos') or [])
            if isinstance(s, str) and 3 < len(s.strip()) < 40]
    cargos = [c.strip().title() for c in (d.get('cargos') or [])
              if isinstance(c, str) and 3 < len(c.strip()) < 40]
    evitar = [e.strip().lower() for e in (d.get('evitar') or [])
              if isinstance(e, str) and 2 < len(e.strip()) < 40]
    # nunca deixa um termo a evitar virar segmento-alvo
    segs = [s for s in segs if not any(e in s for e in evitar)]
    if not segs:
        return {}
    return {'segmentos': list(dict.fromkeys(segs)),
            'cargos': list(dict.fromkeys(cargos)),
            'evitar': list(dict.fromkeys(evitar))}


@app.route('/api/<bot>/config/ia-status')
@login_required
@limiter.limit("6 per minute")
def api_ia_status(bot):
    """Diz se a IA está mesmo respondendo — sem isso a queda pro gerador
    heurístico é silenciosa e o cliente só vê 'o texto está ruim'."""
    if not _AI_KEY:
        return jsonify({
            'ativa': False,
            'motivo': 'O servidor não tem a chave da Anthropic configurada '
                      '(ANTHROPIC_API_KEY).'})
    if _ai_json('Responda somente com este JSON: {"ok": true}',
                max_tokens=32):
        return jsonify({'ativa': True, 'modelo': _AI_MODEL})
    return jsonify({
        'ativa': False,
        'motivo': f'A chave existe, mas a chamada ao modelo {_AI_MODEL} '
                  f'falhou. Veja o log do servidor.'})


@app.route('/api/<bot>/config/generate-terms', methods=['POST'])
@login_required
def api_generate_terms(bot):
    data = request.get_json(silent=True) or {}
    result = _gerar_termos(
        data.get('empresa_nome', ''),
        data.get('descricao', ''),
        data.get('website', ''),
        data.get('estados') or []
    )
    schema = _get_schema()
    evitar = result.get('evitar') or []
    if schema and evitar:
        try:
            with _conn(schema) as conn:
                with conn.cursor() as c:
                    c.execute('UPDATE bot_config SET segmentos_evitar=%s',
                              (psycopg2.extras.Json(evitar),))
                conn.commit()
        except Exception:
            logger.exception('falha ao salvar segmentos_evitar')
    return jsonify({'ok': True, 'termos': result['termos'],
                    'cargos': result['cargos'], 'evitar': evitar})


def _gerar_termos(empresa_nome: str, descricao: str, website: str, estados_selecionados: list = None) -> dict:
    """Gera termos de busca dinamicamente a partir da descricao do usuario."""
    desc_lower = descricao.lower()

    # ── 0. Detectar se descricao e sobre PRODUTOS vendidos ──
    _VERBOS_PRODUTO = ['vendemos', 'fabricamos', 'produzimos', 'oferecemos',
                       'desenvolvemos', 'criamos', 'fornecemos', 'trabalhamos com']
    _is_product_desc = any(v in desc_lower for v in _VERBOS_PRODUTO)

    # Encontrar a frase do produto (tudo entre verbo e primeiro ponto/virgula)
    _produto_frase = ''
    for v in _VERBOS_PRODUTO:
        idx = desc_lower.find(v)
        if idx >= 0:
            rest = desc_lower[idx + len(v):]
            end = len(rest)
            for sep in ['.', ';', ' para ', ' nos ', ' no ', ' na ', ' em ']:
                p = rest.find(sep)
                if p > 0:
                    end = min(end, p)
            _produto_frase = rest[:end].strip(' ,')
            break

    # ── 1. Extrair SEGMENTOS-ALVO (tipos de empresa cliente) ──

    _ORG = (
        r'cooperativa|cerealista|agroindustria|agroindústria|industria|indústria|'
        r'fabrica|fábrica|usina|hospital|clinica|clínica|escola|faculdade|'
        r'escritorio|escritório|construtora|distribuidora|transportadora|'
        r'atacadista|imobiliaria|imobiliária|concessionaria|concessionária|'
        r'mineradora|frigorifico|frigorífico|armazem|armazém|silo|'
        r'laboratorio|laboratório|farmacia|farmácia|drogaria|loja|'
        r'franquia|startup|consultoria|corretora|provedor|agencia|agência|'
        r'hotel|pousada|restaurante|supermercado|academia|grafica|gráfica|'
        r'editora|condominio|condomínio|shopping|oficina|autopecas|autopeças|'
        r'padaria|torrefadora|moinho|beneficiadora|exportadora|'
        r'trading|revendedora|fazenda|pecuaria|pecuária|confinamento|'
        r'pet shop|coworking|call center|software house|'
        r'incorporadora|marmoraria|funilaria|bpo'
    )

    segmentos = []
    seen_segs = set()

    def _add_seg(s):
        s = s.strip()
        if len(s) < 4 or len(s) > 35:
            return
        if s in seen_segs:
            return
        if empresa_nome and empresa_nome.lower() in s:
            return
        rejects = [
            'brasil', 'norte', 'sul', 'sudeste', 'nordeste', 'centro-oeste',
            'grande porte', 'medio porte', 'pequeno porte',
            'gerente', 'diretor', 'coordenador', 'responsavel',
            'compras', 'operacoes', 'infraestrutura', 'vendas',
            'nosso', 'nossa', 'todo', 'toda',
        ]
        sl = s.lower()
        for r in rejects:
            if sl.startswith(r) or sl == r:
                return
        if re.search(r'\b(?:que|quem|onde|como|quando)\b', sl):
            return
        estados_nomes = [
            'sao paulo', 'minas gerais', 'rio de janeiro', 'parana',
            'santa catarina', 'rio grande do sul', 'bahia', 'goias',
            'mato grosso', 'espirito santo', 'pernambuco', 'ceara',
        ]
        if sl in estados_nomes:
            return
        seen_segs.add(s)
        segmentos.append(s)

    # a) Extrai tipos de organizacao — mas ignora se esta na frase de produto
    for m in re.finditer(
        r'\b(' + _ORG + r')(?:\s+(?:de\s+|da\s+|do\s+|das\s+|dos\s+)?[a-záàâãéêíóôõúüç]+){0,2}',
        desc_lower
    ):
        seg = m.group(0).strip()
        pos = m.start()
        # Verifica se esta dentro da frase de produto (olha a FRASE, nao so 30 chars)
        # Encontra inicio da frase (ultimo ponto ou inicio)
        frase_start = max(desc_lower.rfind('.', 0, pos), desc_lower.rfind(';', 0, pos), 0)
        frase = desc_lower[frase_start:pos]
        is_proprio = any(v in frase for v in _VERBOS_PRODUTO)
        if not is_proprio:
            _add_seg(seg)

    # b) Extrai do padrao "cliente ideal e ... de XXXX, YYYY e ZZZZ"
    cliente_match = re.search(
        r'cliente[s]?\s+ideal[^.]*?(?:de|em|para)\s+([^.]+)',
        desc_lower
    )
    if cliente_match:
        trecho = cliente_match.group(1)
        trecho = re.sub(
            r'(?:gerente|diretor|coordenador|responsavel|chefe|head|'
            r'supervisor|dono|proprietario|socio)\s+(?:de\s+)?[^,]+,?\s*',
            '', trecho
        )
        partes = re.split(r'\s*,\s*|\s+e\s+', trecho)
        for parte in partes:
            parte = re.sub(r'^(?:os?|as?|de|da|do|das|dos|uns?|umas?)\s+', '', parte.strip())
            if re.search(_ORG, parte):
                _add_seg(parte)

    # c) Extrai do padrao "atendemos XXXX"
    atende_match = re.search(r'atendemos\s+([^.]+)', desc_lower)
    if atende_match:
        partes = re.split(r'\s*,\s*|\s+e\s+', atende_match.group(1))
        for parte in partes:
            parte = re.sub(r'^(?:os?|as?|de|da|do|das|dos)\s+', '', parte.strip())
            if re.search(_ORG, parte):
                _add_seg(parte)

    # d) INFERIR clientes a partir do contexto de produto/industria
    _INDUSTRY_CLIENTS = {
        'agro': {
            'keywords': ['grão', 'graos', 'grãos', 'soja', 'milho', 'trigo', 'arroz',
                         'tombador', 'calador', 'secador', 'armazenagem', 'armazenamento',
                         'silo', 'moega', 'expedição', 'expedicao', 'colheita',
                         'cereal', 'fertilizante', 'adubo', 'defensivo', 'semente',
                         'irrigação', 'irrigacao', 'plantio', 'safra', 'agro',
                         'agricola', 'agrícola', 'pecuaria', 'pecuária'],
            'clients': ['cooperativa agricola', 'cerealista', 'armazem de graos',
                        'trading agricola', 'agroindustria', 'fazenda',
                        'empresa de armazenagem', 'beneficiadora de graos',
                        'exportadora de graos', 'silo de armazenagem',
                        'unidade de recebimento de graos'],
        },
        'construcao': {
            'keywords': ['construção', 'construcao', 'cimento', 'concreto', 'aço', 'aco',
                         'estrutura metalica', 'estrutura metálica', 'telhado', 'cobertura',
                         'obra', 'edificio', 'edifício', 'pavimentação', 'pavimentacao'],
            'clients': ['construtora', 'incorporadora', 'empreiteira',
                        'empresa de engenharia', 'condominio', 'shopping'],
        },
        'industrial': {
            'keywords': ['hidraulic', 'hidráulic', 'pneumatic', 'pneumátic',
                         'motor', 'valvula', 'válvula', 'bomba', 'compressor',
                         'maquina', 'máquina', 'equipamento industrial',
                         'torno', 'fresa', 'solda', 'metalurgia', 'usinagem',
                         'automação', 'automacao', 'esteira', 'correia'],
            'clients': ['industria', 'fabrica', 'mineradora', 'usina',
                        'metalurgica', 'siderurgica', 'frigorifico'],
        },
        'alimenticio': {
            'keywords': ['alimento', 'alimentício', 'alimenticio', 'embalagem de alimento',
                         'frigorifico', 'frigorífico', 'carne', 'laticinio', 'laticínio',
                         'bebida', 'processamento de alimento'],
            'clients': ['frigorifico', 'laticinio', 'fabrica de alimentos',
                        'industria alimenticia', 'supermercado', 'atacadista'],
        },
        'saude': {
            'keywords': ['saude', 'saúde', 'medico', 'médico', 'hospitalar', 'cirurg',
                         'diagnóstico', 'diagnostico', 'laboratorial', 'clinico', 'clínico',
                         'implante', 'protese', 'prótese', 'odonto'],
            'clients': ['hospital', 'clinica', 'laboratorio', 'farmacia'],
        },
        'logistica': {
            'keywords': ['logistica', 'logística', 'transporte', 'frete', 'carga',
                         'armazem geral', 'armazém geral', 'embalagem', 'palete',
                         'container', 'contêiner', 'rastreamento'],
            'clients': ['transportadora', 'distribuidora', 'atacadista',
                        'operador logistico', 'centro de distribuicao'],
        },
        'energia': {
            'keywords': ['energia', 'solar', 'fotovoltaic', 'eolica', 'eólica',
                         'eletric', 'elétric', 'gerador', 'transformador',
                         'subestação', 'subestacao', 'quadro eletrico'],
            'clients': ['industria', 'fabrica', 'condominio', 'shopping',
                        'cooperativa de energia', 'usina'],
        },
        'ti': {
            'keywords': ['software', 'sistema', 'aplicativo', 'app', 'plataforma',
                         'erp', 'crm', 'saas', 'cloud', 'nuvem', 'dados',
                         'inteligencia artificial', 'automação', 'automacao'],
            'clients': ['empresa de tecnologia', 'startup', 'escritorio',
                        'industria', 'consultoria', 'agencia'],
        },
    }

    if _is_product_desc and len(segmentos) < 3:
        for industry, data in _INDUSTRY_CLIENTS.items():
            if any(kw in desc_lower for kw in data['keywords']):
                for client in data['clients']:
                    _add_seg(client)

    # e) Fallback: palavras-chave frequentes — mas EXCLUI termos de produto
    if not segmentos:
        from collections import Counter
        stops = {
            'para', 'como', 'mais', 'nosso', 'nossa', 'nossos', 'nossas',
            'empresa', 'ideal', 'cliente', 'objetivo', 'meta', 'foco',
            'entre', 'desde', 'sobre', 'esse', 'essa', 'este', 'esta',
            'tambem', 'pode', 'deve', 'todo', 'toda', 'todos', 'todas',
            'muito', 'menos', 'cada', 'outro', 'outra', 'mesmo', 'mesma',
            'qual', 'quando', 'onde', 'porque', 'pois', 'ainda',
            'vendemos', 'oferecemos', 'somos', 'temos', 'fazemos',
            'atendemos', 'trabalhamos', 'atuamos', 'produzimos',
            'fabricamos', 'fornecemos', 'criamos', 'desenvolvemos',
            'servico', 'produto', 'solucao', 'sistema', 'plataforma',
            'brasil', 'nacional', 'porte',
            'qualidade', 'performance', 'alta', 'melhor', 'custo',
            'beneficio', 'desde', 'estados', 'estado',
            'equipamento', 'equipamentos', 'recebimento', 'expedicao',
        }
        palavras = re.findall(r'[a-záàâãéêíóôõúüç]{5,}', desc_lower)
        freq = Counter(p for p in palavras if p not in stops)
        segmentos = [w for w, _ in freq.most_common(8)]

    # ── 2. Extrair REGIOES / CIDADES ──
    TODAS_CIDADES = {
        'sul': ['Curitiba', 'Porto Alegre', 'Florianopolis', 'Londrina', 'Maringa',
                'Cascavel', 'Ponta Grossa', 'Chapeco', 'Joinville', 'Blumenau',
                'Caxias do Sul', 'Passo Fundo', 'Novo Hamburgo', 'Santa Maria',
                'Pelotas', 'Guarapuava', 'Toledo', 'Francisco Beltrao'],
        'centro-oeste': ['Goiania', 'Brasilia', 'Campo Grande', 'Cuiaba',
                         'Anapolis', 'Dourados', 'Rondonopolis', 'Rio Verde',
                         'Sinop', 'Lucas do Rio Verde', 'Sorriso',
                         'Primavera do Leste', 'Itumbiara'],
        'sudeste': ['Sao Paulo', 'Campinas', 'Ribeirao Preto', 'Sorocaba',
                    'Sao Jose dos Campos', 'Piracicaba', 'Belo Horizonte',
                    'Uberlandia', 'Rio de Janeiro', 'Vitoria', 'Jundiai',
                    'Bauru', 'Franca', 'Uberaba', 'Juiz de Fora'],
        'nordeste': ['Salvador', 'Recife', 'Fortaleza', 'Sao Luis', 'Natal',
                     'Joao Pessoa', 'Aracaju', 'Maceio', 'Teresina',
                     'Feira de Santana', 'Petrolina', 'Barreiras'],
        'norte': ['Manaus', 'Belem', 'Porto Velho', 'Palmas', 'Macapa'],
    }
    ESTADOS_POR_REGIAO = {
        'sul': ['PR', 'SC', 'RS'],
        'centro-oeste': ['GO', 'MT', 'MS', 'DF'],
        'sudeste': ['SP', 'MG', 'RJ', 'ES'],
        'nordeste': ['BA', 'PE', 'CE', 'MA', 'RN', 'PB', 'SE', 'AL', 'PI'],
        'norte': ['AM', 'PA', 'TO', 'RO', 'AC', 'RR', 'AP'],
    }

    _UF_REGIAO = {
        'PR': 'sul', 'SC': 'sul', 'RS': 'sul',
        'GO': 'centro-oeste', 'MT': 'centro-oeste', 'MS': 'centro-oeste', 'DF': 'centro-oeste',
        'SP': 'sudeste', 'MG': 'sudeste', 'RJ': 'sudeste', 'ES': 'sudeste',
        'BA': 'nordeste', 'PE': 'nordeste', 'CE': 'nordeste', 'MA': 'nordeste',
        'RN': 'nordeste', 'PB': 'nordeste', 'SE': 'nordeste', 'AL': 'nordeste', 'PI': 'nordeste',
        'AM': 'norte', 'PA': 'norte', 'TO': 'norte', 'RO': 'norte',
        'AC': 'norte', 'RR': 'norte', 'AP': 'norte',
    }

    if estados_selecionados:
        regioes_match = list({_UF_REGIAO[uf] for uf in estados_selecionados if uf in _UF_REGIAO})
        estados = list(estados_selecionados)
    else:
        regioes_match = []
        for regiao in TODAS_CIDADES:
            if re.search(r'\b' + re.escape(regiao) + r'\b', desc_lower):
                regioes_match.append(regiao)
        for uf, reg in _UF_REGIAO.items():
            if re.search(r'\b' + uf + r'\b', descricao):
                if reg not in regioes_match:
                    regioes_match.append(reg)
        if not regioes_match:
            regioes_match = list(TODAS_CIDADES.keys())
        estados = []
        for reg in regioes_match:
            estados.extend(ESTADOS_POR_REGIAO.get(reg, []))
        estados = list(dict.fromkeys(estados))

    # Cidade -> UF. Sem isso, escolher só PR trazia cidade de SC e RS,
    # porque as cidades vinham da REGIÃO inteira e não dos estados marcados.
    CIDADE_UF = {
        'Curitiba': 'PR', 'Londrina': 'PR', 'Maringa': 'PR',
        'Cascavel': 'PR', 'Ponta Grossa': 'PR', 'Guarapuava': 'PR',
        'Toledo': 'PR', 'Francisco Beltrao': 'PR',
        'Florianopolis': 'SC', 'Chapeco': 'SC', 'Joinville': 'SC',
        'Blumenau': 'SC',
        'Porto Alegre': 'RS', 'Caxias do Sul': 'RS', 'Passo Fundo': 'RS',
        'Novo Hamburgo': 'RS', 'Santa Maria': 'RS', 'Pelotas': 'RS',
        'Goiania': 'GO', 'Anapolis': 'GO', 'Rio Verde': 'GO',
        'Itumbiara': 'GO', 'Brasilia': 'DF',
        'Campo Grande': 'MS', 'Dourados': 'MS',
        'Cuiaba': 'MT', 'Rondonopolis': 'MT', 'Sinop': 'MT',
        'Lucas do Rio Verde': 'MT', 'Sorriso': 'MT',
        'Primavera do Leste': 'MT',
        'Sao Paulo': 'SP', 'Campinas': 'SP', 'Ribeirao Preto': 'SP',
        'Sorocaba': 'SP', 'Sao Jose dos Campos': 'SP', 'Piracicaba': 'SP',
        'Jundiai': 'SP', 'Bauru': 'SP', 'Franca': 'SP',
        'Belo Horizonte': 'MG', 'Uberlandia': 'MG', 'Uberaba': 'MG',
        'Juiz de Fora': 'MG',
        'Rio de Janeiro': 'RJ', 'Vitoria': 'ES',
        'Salvador': 'BA', 'Feira de Santana': 'BA', 'Barreiras': 'BA',
        'Recife': 'PE', 'Petrolina': 'PE', 'Fortaleza': 'CE',
        'Sao Luis': 'MA', 'Natal': 'RN', 'Joao Pessoa': 'PB',
        'Aracaju': 'SE', 'Maceio': 'AL', 'Teresina': 'PI',
        'Manaus': 'AM', 'Belem': 'PA', 'Porto Velho': 'RO',
        'Palmas': 'TO', 'Macapa': 'AP',
    }

    cidades = []
    for reg in regioes_match:
        cidades.extend(TODAS_CIDADES.get(reg, []))
    cidades = list(dict.fromkeys(cidades))
    if estados_selecionados:
        ufs_alvo = set(estados_selecionados)
        cidades = [c for c in cidades if CIDADE_UF.get(c) in ufs_alvo]
    # a UF entra no termo: "autopecas Curitiba PR" acha menos empresa de fora
    cidades = [f'{c} {CIDADE_UF[c]}' if c in CIDADE_UF else c
               for c in cidades]

    # ── 3. Extrair CARGOS ──
    cargos = []
    for m in re.finditer(
        r'\b((?:gerente|diretor|coordenador|responsavel|responsável|'
        r'chefe|head|supervisor|proprietario|proprietário|'
        r'socio|sócio|dono|ceo|cfo|cto|coo)'
        r'(?:\s+(?:de|da|do|geral|comercial|industrial|administrativo|'
        r'financeiro|operacoes|operações|compras|infraestrutura|'
        r'producao|produção|logistica|logística|marketing|vendas|'
        r'agricola|agrícola|tecnico|técnico|ti|rh|recursos\s+humanos))*)',
        desc_lower
    ):
        c = m.group(0).strip().title()
        if len(c) > 3 and c not in cargos:
            cargos.append(c)

    cargos_base = [
        'Diretor Geral', 'Diretor Comercial', 'Proprietario',
        'Socio-diretor', 'CEO', 'Gerente Administrativo',
        'Gerente Comercial', 'Gerente de Operacoes',
    ]
    cargos = list(dict.fromkeys(cargos + cargos_base))

    # ── 3.5 IA: substitui segmentos/cargos heuristicos quando disponivel ──
    _icp = _ai_icp(empresa_nome, descricao)
    evitar = _icp.get('evitar') or []
    if _icp.get('segmentos'):
        segmentos = _icp['segmentos']
    if _icp.get('cargos'):
        cargos = list(dict.fromkeys(_icp['cargos'] + cargos_base))
    # Sem isso, "A X é uma consultoria..." fazia "consultoria" virar
    # segmento-alvo e a busca trazia os concorrentes do cliente.
    if evitar:
        segmentos = [s for s in segmentos
                     if not any(e in s.lower() for e in evitar)]

    if not segmentos:
        segmentos = ['industria', 'distribuidora', 'construtora',
                     'cooperativa', 'transportadora']
    if not cidades:
        cidades = ['Brasil']

    # ── 4. Gerar termos ──
    PADROES = [
        '{seg} {loc} contato site:.com.br',
        '{seg} {loc} telefone email',
        '{seg} {loc} quem somos',
        'empresas de {seg} {loc}',
        '{seg} {loc} endereco telefone',
        '{seg} {loc} CNPJ contato',
        'lista {seg} {loc}',
        'diretorio {seg} {loc}',
    ]

    termos = set()
    for seg in segmentos:
        n_cids = min(6, len(cidades))
        cids = random.sample(cidades, n_cids)
        for cid in cids:
            pat = random.choice(PADROES)
            termos.add(pat.format(seg=seg, loc=cid))
        ufs = random.sample(estados, min(3, len(estados)))
        for uf in ufs:
            termos.add(f'{seg} {uf} contato site:.com.br')

    # Com poucos segmentos e um estado só, as combinações não chegam a 130 e o
    # laço girava para sempre, travando a requisição: limita as tentativas
    for _ in range(5000):
        if len(termos) >= 130:
            break
        seg = random.choice(segmentos)
        loc = random.choice(cidades + estados)
        pat = random.choice(PADROES)
        termos.add(pat.format(seg=seg, loc=loc))

    lista = list(termos)
    random.shuffle(lista)
    return {'termos': lista, 'cargos': cargos, 'evitar': evitar}






# --- API Tokens ---

@app.route('/api/<bot>/tokens', methods=['GET'])
@login_required
def api_list_tokens(bot):
    uid = session.get('user_id')
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute("""SELECT id, label, ativo, criado_em,
                            '••••' || COALESCE(token_final, RIGHT(token, 6)) AS token_preview
                     FROM api_tokens WHERE user_id = %s ORDER BY criado_em DESC""", (uid,))
        rows = [dict(r) for r in c.fetchall()]
        return jsonify(rows)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/api/<bot>/tokens', methods=['POST'])
@login_required
def api_create_token(bot):
    ok, msg = _check_feature('api_tokens')
    if not ok:
        return jsonify({'error': msg}), 403
    uid = session.get('user_id')
    data = request.get_json(silent=True) or {}
    label = data.get('label', 'Token API')
    token = secrets.token_urlsafe(32)
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        # só o hash vai para o banco; o token aparece uma única vez, nesta resposta
        c.execute('INSERT INTO api_tokens (user_id, token_hash, token_final, label) '
                  'VALUES (%s,%s,%s,%s) RETURNING id',
                  (uid, hashlib.sha256(token.encode('utf-8')).hexdigest(), token[-6:], label))
        tid = c.fetchone()['id']
        conn.commit()
        return jsonify({'ok': True, 'id': tid, 'token': token,
                        'aviso': 'Salve este token — não será exibido novamente'})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/api/<bot>/tokens/<int:token_id>', methods=['DELETE'])
@login_required
def api_revoke_token(bot, token_id):
    uid = session.get('user_id')
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('UPDATE api_tokens SET ativo=FALSE WHERE id=%s AND user_id=%s', (token_id, uid))
        conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


# =============================================================================
# API PÚBLICA — Bearer token
# =============================================================================

@app.route('/api/v1/leads', methods=['GET'])
@token_required
def public_list_leads():
    schema = request.token_user['schema_name']
    page = request.args.get('page', 1, type=int)
    per_page = max(1, min(request.args.get('per_page', 50, type=int), 200))
    offset = (max(1, page) - 1) * per_page
    status = request.args.get('status')
    try:
        conn = _conn(schema)
        c = conn.cursor()
        sql = """SELECT id, nome_fantasia, telefone, email, whatsapp, segmento,
                        status, score, cidade, estado, encontrado_em, email_enviado
                 FROM empresas"""
        params = []
        if status:
            sql += ' WHERE status = %s'
            params.append(status)
        sql += ' ORDER BY encontrado_em DESC LIMIT %s OFFSET %s'
        params.extend([per_page, offset])
        c.execute(sql, params)
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return jsonify({'leads': rows, 'total': len(rows),
                        'page': page, 'per_page': per_page})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/v1/leads', methods=['POST'])
@token_required
def public_create_lead():
    schema = request.token_user['schema_name']
    uid = request.token_user.get('user_id') or request.token_user.get('id')
    ok, msg = _check_lead_limit(schema, uid=uid)
    if not ok:
        return jsonify({'error': msg, 'limit_reached': True}), 403
    data = request.get_json(silent=True) or {}
    nome = (data.get('nome_fantasia') or '').strip()
    if not nome:
        return jsonify({'error': 'nome_fantasia obrigatorio'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""INSERT INTO empresas
            (nome_fantasia, email, telefone, whatsapp, segmento, fonte, score, status)
            VALUES (%s,%s,%s,%s,%s,'api',%s,'novo') RETURNING id""",
                  (nome, data.get('email'), data.get('telefone'),
                   data.get('whatsapp'), data.get('segmento', ''), data.get('score', 50)))
        new_id = c.fetchone()['id']
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'id': new_id}), 201
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/v1/leads/<int:lead_id>', methods=['PUT'])
@token_required
def public_update_lead(lead_id):
    schema = request.token_user['schema_name']
    data = request.get_json(silent=True) or {}
    allowed = {'status', 'score', 'segmento', 'demo_status', 'email', 'telefone'}
    fields = {k: v for k, v in data.items() if k in allowed}
    if not fields:
        return jsonify({'error': 'nenhum campo valido'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        sets = ', '.join(f'{k} = %s' for k in fields)
        c.execute(f'UPDATE empresas SET {sets} WHERE id = %s', list(fields.values()) + [lead_id])
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# =============================================================================
# AGENDA (Calendário interno)
# =============================================================================

@app.route('/api/<bot>/agenda')
@login_required
def api_agenda(bot):
    schema = _get_schema()
    mes = request.args.get('mes')  # formato YYYY-MM
    try:
        conn = _conn(schema)
        c = conn.cursor()
        if mes:
            c.execute("""SELECT a.*, e.nome_fantasia
                         FROM agenda a LEFT JOIN empresas e ON a.empresa_id = e.id
                         WHERE TO_CHAR(a.data_inicio, 'YYYY-MM') = %s
                         ORDER BY a.data_inicio ASC""", (mes,))
        else:
            c.execute("""SELECT a.*, e.nome_fantasia
                         FROM agenda a LEFT JOIN empresas e ON a.empresa_id = e.id
                         WHERE a.data_inicio >= NOW() - INTERVAL '7 days'
                         ORDER BY a.data_inicio ASC LIMIT 100""")
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return jsonify(rows)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/agenda', methods=['POST'])
@login_required
def api_add_evento(bot):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    titulo = (data.get('titulo') or '').strip()
    data_inicio = data.get('data_inicio')
    if not titulo or not data_inicio:
        return jsonify({'error': 'titulo e data_inicio obrigatórios'}), 400
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""INSERT INTO agenda (empresa_id, titulo, descricao, data_inicio, data_fim, tipo, local)
                     VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                  (data.get('empresa_id') or None, titulo,
                   data.get('descricao') or None, data_inicio,
                   data.get('data_fim') or None,
                   data.get('tipo', 'reuniao'),
                   data.get('local') or None))
        eid = c.fetchone()['id']
        # Log atividade se vinculado a empresa
        if data.get('empresa_id'):
            c.execute("""INSERT INTO atividades (empresa_id, tipo, descricao)
                         VALUES (%s, 'reuniao', %s)""",
                      (data['empresa_id'], f'Agendado: {titulo} em {data_inicio}'))
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'id': eid})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/agenda/<int:evento_id>', methods=['PUT'])
@login_required
def api_update_evento(bot, evento_id):
    schema = _get_schema()
    data = request.get_json(silent=True) or {}
    try:
        conn = _conn(schema)
        c = conn.cursor()
        if 'concluido' in data:
            c.execute('UPDATE agenda SET concluido = %s WHERE id = %s',
                      (data['concluido'], evento_id))
        allowed = {'titulo', 'descricao', 'data_inicio', 'data_fim', 'tipo', 'local', 'empresa_id'}
        fields = {k: v for k, v in data.items() if k in allowed and v is not None}
        if fields:
            sets = ', '.join(f'{k} = %s' for k in fields)
            c.execute(f'UPDATE agenda SET {sets} WHERE id = %s',
                      list(fields.values()) + [evento_id])
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/agenda/<int:evento_id>', methods=['DELETE'])
@login_required
def api_delete_evento(bot, evento_id):
    schema = _get_schema()
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute('DELETE FROM agenda WHERE id = %s', (evento_id,))
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# =============================================================================
# GERAR MENSAGEM WHATSAPP (sem IA)
# =============================================================================

@app.route('/api/<bot>/config/generate-msg', methods=['POST'])
@login_required
def api_generate_msg(bot):
    data = request.get_json(silent=True) or {}
    empresa = data.get('empresa_nome', '')
    descricao = data.get('descricao', '')
    website = data.get('website', '').strip()
    if not descricao:
        return jsonify({'error': 'Preencha a descrição da empresa'}), 400

    tipo = data.get('tipo', 'whatsapp')

    site_link = ''
    if website:
        url = website if website.startswith('http') else f'https://{website}'
        site_link = '\n\n🔗 ' + url

    ia = _ai_copy(empresa, descricao, website)
    link_var = '{{link_agenda}}' if tipo == 'followup' else '{{cal_link}}'
    texto_ia = ia.get('whatsapp_followup' if tipo == 'followup'
                      else 'whatsapp')

    if texto_ia:
        mensagem = texto_ia + '\n\n' + link_var + site_link
    else:
        pitch = _extrair_pitch(descricao, empresa, max_chars=100)
        if tipo == 'followup':
            mensagem = (
                "{{nome}}, tudo bem? Te mandei uma mensagem recentemente.\n\n"
                "Sou da " + empresa + ". " + pitch + ".\n\n"
                "Teria 15 min para uma conversa rápida?\n"
                + link_var + site_link
            )
        else:
            mensagem = (
                "Oi {{nome}}, tudo bem? 👋\n\n"
                "Sou da " + empresa + ". " + pitch + ".\n\n"
                "Posso te mostrar em 15 min como funciona na prática?\n"
                + link_var + site_link
            )

    return jsonify({'ok': True, 'mensagem': mensagem, 'ia': bool(texto_ia)})


@app.route('/api/<bot>/config/generate-email', methods=['POST'])
@login_required
def api_generate_email(bot):
    data = request.get_json(silent=True) or {}
    empresa = data.get('empresa_nome', '') or 'Sua Empresa'
    descricao = data.get('descricao', '')
    website = data.get('website', '').strip()
    if not descricao:
        return jsonify({'error': 'Preencha a descrição da empresa'}), 400

    ia = _ai_copy(empresa, descricao, website)
    pitch = ia.get('pitch') or _extrair_pitch(descricao, empresa, max_chars=150)
    cor_header = data.get('cor_header') or '#1a2332'
    cor_btn = data.get('cor_botao') or '#2563eb'
    cor_texto = data.get('cor_texto') or '#ffffff'
    if cor_header == '#1a2332' and website:
        site_h, site_b = _extrair_cores_site(website)
        cor_header = site_h
        cor_btn = site_b if cor_btn == '#2563eb' else cor_btn
    site_url = ''
    site_limpo = ''
    if website:
        site_url = website if website.startswith('http') else f'https://{website}'
        site_limpo = re.sub(r'^https?://(www\.)?', '', website).rstrip('/')

    site_link_inline = ''
    if site_url:
        site_link_inline = (
            ' (<a href="' + site_url + '" style="color:' + cor_btn
            + ';text-decoration:none;border-bottom:1px solid ' + cor_btn + ';">'
            + site_limpo + '</a>)')

    site_footer = ''
    if site_url:
        site_footer = (
            '<a href="' + site_url
            + '" style="color:#6b7280;text-decoration:none;border-bottom:1px solid #d1d5db;">'
            + site_limpo + '</a>')

    intro = ia.get('email_intro') or ''
    html = _build_email_html(
        empresa=empresa, pitch=pitch, cor_header=cor_header,
        cor_btn=cor_btn, cor_texto=cor_texto,
        site_link_inline=site_link_inline, site_footer=site_footer,
        site_url=site_url, intro=intro)

    assunto = ia.get('assunto') or '{{nome}}, posso te mostrar algo?'
    return jsonify({'ok': True, 'html': html, 'assunto': assunto,
                    'ia': bool(ia)})


def _build_email_html(*, empresa, pitch, cor_header, cor_btn, cor_texto,
                      site_link_inline, site_footer, site_url, intro=''):
    """Monta o HTML profissional do email de prospecção."""
    site_display = site_url.replace("https://", "").replace("http://", "").rstrip("/") if site_url else ''

    if intro:
        intro_txt = (intro.replace('&', '&amp;').replace('<', '&lt;')
                     .replace('>', '&gt;'))
    else:
        intro_txt = ('Sou da <strong>' + empresa + '</strong>' + site_link_inline
                     + ' e estou entrando em contato para apresentar '
                     'rapidamente o que fazemos.')

    header_site_row = ''
    if site_display:
        header_site_row = (
            '<tr><td style="padding:6px 48px 0;font-family:Segoe UI,Arial,sans-serif;'
            'font-size:12px;color:' + cor_texto + ';opacity:0.6;letter-spacing:0.5px;">'
            + site_display + '</td></tr>')

    footer_site = ''
    if site_footer:
        footer_site = '<br>' + site_footer

    site_btn = ''
    if site_url:
        site_btn = (
            '<tr><td align="center" style="padding:16px 0 0;">'
            '<a href="' + site_url + '" style="font-family:Segoe UI,Arial,sans-serif;'
            'font-size:13px;color:' + cor_btn + ';text-decoration:none;">'
            'Conheça nosso site &rarr;</a></td></tr>')

    # btn_light: versão clara da cor do botão para backgrounds
    # Converte hex para RGB e mistura com branco
    try:
        r = int(cor_btn[1:3], 16)
        g = int(cor_btn[3:5], 16)
        b = int(cor_btn[5:7], 16)
        btn_bg = f"#{min(r+200,255):02x}{min(g+200,255):02x}{min(b+200,255):02x}"
        btn_border = f"#{min(r+140,255):02x}{min(g+140,255):02x}{min(b+140,255):02x}"
    except Exception:
        btn_bg = '#e0e7ff'
        btn_border = '#c7d2fe'

    return f'''<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>{empresa}</title>
</head>
<body style="margin:0;padding:0;background-color:#f3f4f6;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#f3f4f6;">
<tr><td align="center" style="padding:40px 16px;">

<!-- CARD -->
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">

<!-- HEADER BAR -->
<tr><td style="background-color:{cor_header};padding:36px 48px 30px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
<tr>
<td style="font-family:Segoe UI,Arial,sans-serif;font-size:24px;font-weight:800;color:{cor_texto};letter-spacing:-0.5px;">{empresa}</td>
</tr>
{header_site_row}
</table>
</td></tr>

<!-- ACCENT -->
<tr><td style="background-color:{cor_btn};height:3px;font-size:0;">&nbsp;</td></tr>

<!-- GREETING -->
<tr><td style="background-color:#ffffff;padding:36px 48px 0;">
<p style="margin:0;font-family:Segoe UI,Arial,sans-serif;font-size:16px;line-height:1.6;color:#1f2937;">
Olá <strong>{{{{nome}}}}</strong>,
</p>
</td></tr>

<!-- INTRO -->
<tr><td style="background-color:#ffffff;padding:20px 48px 0;">
<p style="margin:0;font-family:Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.75;color:#374151;">
{intro_txt}
</p>
</td></tr>

<!-- PITCH CARD -->
<tr><td style="background-color:#ffffff;padding:24px 48px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
       style="background-color:{btn_bg};border-left:4px solid {cor_btn};border-radius:0 8px 8px 0;">
<tr><td style="padding:20px 24px;">
<p style="margin:0;font-family:Segoe UI,Arial,sans-serif;font-size:14px;line-height:1.7;color:#1e293b;">
<strong style="font-size:15px;">Sobre a {empresa}:</strong><br>
{pitch}.
</p>
</td></tr>
</table>
</td></tr>

<!-- CTA TEXT -->
<tr><td style="background-color:#ffffff;padding:0 48px 28px;">
<p style="margin:0;font-family:Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.75;color:#374151;">
Teria <strong>15 minutos</strong> para uma conversa rápida? Posso te mostrar como funciona na prática.
</p>
</td></tr>

<!-- CTA BUTTON -->
<tr><td align="center" style="background-color:#ffffff;padding:0 48px 12px;">
<table role="presentation" cellpadding="0" cellspacing="0">
<tr><td style="background-color:{cor_btn};border-radius:10px;">
<a href="{{{{link_agenda}}}}" style="display:inline-block;font-family:Segoe UI,Arial,sans-serif;font-size:15px;font-weight:700;color:#ffffff;text-decoration:none;padding:16px 48px;letter-spacing:0.3px;">
&#128197; Agendar conversa de 15 min
</a>
</td></tr>
</table>
</td></tr>

<!-- SITE LINK -->
{site_btn}

<!-- SPACER -->
<tr><td style="background-color:#ffffff;padding:16px 0 0;font-size:0;">&nbsp;</td></tr>

<!-- DIVIDER -->
<tr><td style="background-color:#ffffff;padding:0 48px;">
<div style="border-top:1px solid #e5e7eb;"></div>
</td></tr>

<!-- FOOTER -->
<tr><td style="background-color:#ffffff;padding:20px 48px 28px;">
<p style="margin:0;font-family:Segoe UI,Arial,sans-serif;font-size:11px;color:#9ca3af;text-align:center;line-height:1.6;">
<strong style="color:#6b7280;">{empresa}</strong>{footer_site}
</p>
</td></tr>

</table>
<!-- /CARD -->

</td></tr>
</table>
</body>
</html>'''


def _polir_final(t):
    """Remove sobra pendurada no fim da frase (infinitivo, preposição)."""
    ant = None
    while t != ant:
        ant = t
        t = t.strip().rstrip(' ,;:.')
        # "...construtoras a implantar" -> "...construtoras"
        t = re.sub(r'\s+(?:a|para|de|em|com)\s+\w+(?:ar|er|ir)$', '', t,
                   flags=re.IGNORECASE)
        # preposição/conjunção solta no fim
        t = re.sub(r'\s+(?:e|ou|de|da|do|das|dos|em|para|a|o|que|com|'
                   r'na|no|nas|nos)$', '', t, flags=re.IGNORECASE)
    return t


def _cortar_frase(p, limite):
    """Corta em fronteira de oração — nunca no meio de uma ideia."""
    p = p.strip().rstrip(' ,;:.')
    if len(p) <= limite:
        return _polir_final(p) if p.endswith((' a', ' de', ' e')) else p
    corte = p[:limite]
    minimo = limite * 0.35

    cand = ''
    if ',' in corte:
        c = corte.rsplit(',', 1)[0].strip()
        if len(c) >= minimo:
            cand = c

    if not cand:
        melhor = -1
        for con in (' que ', ' para ', ' com ', ' e ', ' a '):
            idx = corte.rfind(con)
            if idx > melhor:
                melhor = idx
        if melhor >= minimo:
            cand = corte[:melhor]

    if not cand:
        cand = corte.rsplit(' ', 1)[0]

    return _polir_final(cand)


def _extrair_pitch(descricao, empresa_nome='', max_chars=150):
    """Extrai a frase de PRODUTO/SERVIÇO da descrição para usar em mensagens."""
    _REJEITAR = [
        'nosso cliente', 'cliente ideal', 'público-alvo', 'publico-alvo',
        'atendemos', 'atuamos', 'foco em', 'focamos',
        'pequeno porte', 'médio porte', 'grande porte',
        'centro-oeste', 'sul do brasil', 'norte do brasil',
    ]
    _PRODUTO = [
        'vendemos', 'fabricamos', 'produzimos', 'oferecemos',
        'desenvolvemos', 'fornecemos', 'trabalhamos com',
        'somos', 'é uma', 'é um',
    ]
    _BENEFICIO = [
        'produtividade', 'economia', 'reduz', 'aumenta', 'controle',
        'proteg', 'seguran', 'resultado', 'otimiz', 'eficiên',
        'automatiz', 'agilidade', 'evita', 'elimin',
        'garante', 'melhora', 'simplifica', 'acelera', 'monitora',
        'permite', 'ajuda', 'facilita',
    ]

    frases = re.split(r'(?<=[.!?])\s+', descricao.strip())
    frases = [f.rstrip('.').strip() for f in frases if len(f.strip()) > 10]
    if not frases:
        return descricao[:max_chars]

    def _limpar(frase):
        p = frase
        # "A AndersTech é uma consultoria..." -> "consultoria..."
        # exige artigo depois do verbo, pra não confundir "é" com "e" conjunção
        p = re.sub(r'^(?:O|A)\s+(?:\S+\s+){1,3}?(?:é|e|eh)\s+(?:um|uma)\s+',
                    '', p, flags=re.IGNORECASE)
        # "A AndersTech ajuda ..." -> "ajuda ..." (verbo sem ambiguidade)
        p = re.sub(r'^(?:O|A)\s+(?:\S+\s+){1,3}?'
                    r'(?:é|permite|ajuda|oferece|fornece|atua|desenvolve)\s+',
                    '', p, flags=re.IGNORECASE)
        p = re.sub(r'^(?:O objetivo [eé]|A meta [eé]|O foco [eé]|Nosso objetivo [eé]|Nós)\s+',
                    '', p, flags=re.IGNORECASE)
        p = re.sub(r'^O sistema\s+', '', p, flags=re.IGNORECASE)
        p = re.sub(r'^(?:Vendemos|Fabricamos|Produzimos|Oferecemos|Desenvolvemos|Fornecemos)\s+',
                    '', p, flags=re.IGNORECASE)
        p = re.sub(r'^Somos\s+(?:uma?\s+)?', '', p, flags=re.IGNORECASE)
        if p:
            p = p[0].upper() + p[1:]
        return _cortar_frase(p, max_chars)

    def _rejeitada(frase):
        fl = frase.lower()
        return any(r in fl for r in _REJEITAR)

    for frase in reversed(frases):
        fl = frase.lower()
        if not _rejeitada(frase) and any(b in fl for b in _BENEFICIO):
            return _limpar(frase)

    for frase in frases:
        fl = frase.lower()
        if not _rejeitada(frase) and any(p in fl for p in _PRODUTO):
            return _limpar(frase)

    for frase in frases:
        if not _rejeitada(frase):
            return _limpar(frase)

    return _limpar(frases[0])


def _extrair_cores_site(website):
    """Extrai cores primárias do CSS/HTML do site. Retorna (cor_header, cor_btn)."""
    if not website:
        return '#1a2332', '#2563eb'
    try:
        import requests as req
        url = website if website.startswith('http') else f'https://{website}'
        resp = req.get(url, timeout=8,
                       headers={'User-Agent': 'Mozilla/5.0'})
        text = resp.text[:20000]
        hex_colors = re.findall(r'#([0-9a-fA-F]{6})\b', text)
        neutrals = {
            '000000', 'ffffff', '333333', '666666', '999999', 'aaaaaa',
            'bbbbbb', 'cccccc', 'dddddd', 'eeeeee', 'f0f0f0', 'f5f5f5',
            'fafafa', 'f8f8f8', 'e5e5e5', 'f4f4f4', 'f9f9f9', 'fbfbfb',
            'f7f7f7', 'f1f1f1', 'e0e0e0', 'd0d0d0', 'c0c0c0', 'b0b0b0',
            'a0a0a0', '808080', '404040', '1a1a1a', '2d2d2d', '4a4a4a',
        }
        filtered = [c.lower() for c in hex_colors if c.lower() not in neutrals]
        if filtered:
            from collections import Counter
            top = Counter(filtered).most_common(2)
            cor_header = '#' + top[0][0]
            cor_btn = '#' + (top[1][0] if len(top) > 1 else top[0][0])
            return cor_header, cor_btn
    except Exception:
        pass
    return '#1a2332', '#2563eb'


# =============================================================================
# LGPD — DIREITOS DO TITULAR (Art. 18)
# =============================================================================

@app.route('/api/meus-dados/exportar', methods=['GET'])
@login_required
def api_exportar_dados():
    """Exporta todos os dados pessoais do usuario (LGPD Art. 18)."""
    uid = session.get('user_id')
    schema = _get_schema()
    dados = {'usuario': {}, 'leads': [], 'contatos': [], 'config': {}, 'pagamentos': []}
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT id, email, empresa_nome, website, plano, plano_expira, criado_em FROM users WHERE id = %s', (uid,))
        user = c.fetchone()
        if user:
            dados['usuario'] = _serialize_row(dict(user))
        c.execute('SELECT * FROM pagamentos WHERE user_id = %s ORDER BY criado_em DESC', (uid,))
        dados['pagamentos'] = [_serialize_row(dict(r)) for r in c.fetchall()]
    except Exception:
        logger.exception('Erro ao exportar dados publicos')
    finally:
        if conn:
            conn.close()
    conn2 = None
    try:
        conn2 = _conn(schema)
        c2 = conn2.cursor()
        c2.execute('SELECT * FROM empresas ORDER BY id')
        dados['leads'] = [_serialize_row(dict(r)) for r in c2.fetchall()]
        c2.execute('SELECT * FROM contatos ORDER BY id')
        dados['contatos'] = [_serialize_row(dict(r)) for r in c2.fetchall()]
        c2.execute('SELECT empresa_nome, website, descricao, termos_busca, email_remetente, email_remetente_nome FROM bot_config LIMIT 1')
        cfg = c2.fetchone()
        if cfg:
            dados['config'] = _serialize_row(dict(cfg))
    except Exception:
        logger.exception('Erro ao exportar dados do schema')
    finally:
        if conn2:
            conn2.close()
    resp = make_response(json.dumps(dados, ensure_ascii=False, indent=2, default=str))
    resp.headers['Content-Type'] = 'application/json; charset=utf-8'
    resp.headers['Content-Disposition'] = f'attachment; filename=turbovenda_dados_{uid}.json'
    return resp


@app.route('/api/meus-dados/excluir', methods=['POST'])
@limiter.limit("3 per hour")
@login_required
def api_excluir_dados():
    """Exclui conta e todos os dados pessoais (LGPD Art. 18 - direito ao esquecimento).
    O registro do pagamento fica (obrigação fiscal, LGPD art. 16, I): valor,
    plano, status, id do Mercado Pago e datas, sem o vínculo com a conta. Antes
    era apagado e a receita do app deixava de bater com o Mercado Pago."""
    uid = session.get('user_id')
    schema = _get_schema()
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute(psql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(psql.Identifier(schema)))
        c.execute('UPDATE pagamentos SET user_id = NULL WHERE user_id = %s', (uid,))
        c.execute('DELETE FROM api_tokens WHERE user_id = %s', (uid,))
        c.execute('DELETE FROM users WHERE id = %s', (uid,))
        conn.commit()
        logger.info(f'LGPD: usuario {uid} excluido com sucesso')
    except Exception:
        logger.exception(f'Erro ao excluir dados do usuario {uid}')
        if conn:
            conn.rollback()
        return jsonify({'error': 'Erro ao excluir dados. Contate suporte@turbovenda.com.br'}), 500
    finally:
        if conn:
            conn.close()
    session.clear()
    return jsonify({'ok': True, 'msg': 'Conta e dados excluidos com sucesso.'})


# =============================================================================
# HEALTH
# =============================================================================

@app.route('/health')
@app.route('/ready')
def health():
    """Usado pelo healthcheck do Railway: só responde 200 se o banco responde.
    O erro vai para o log, nunca para a resposta pública (QA-SEC-008: a
    mensagem do driver trazia host e usuário do banco)."""
    try:
        conn = _conn()
        try:
            c = conn.cursor()
            c.execute('SELECT 1')
        finally:
            conn.close()
        return jsonify({'status': 'ok', 'version': '2.1', 'db': 'ok'})
    except Exception:
        logger.exception('health: banco indisponível')
        return jsonify({'status': 'degraded', 'version': '2.1', 'db': 'falha'}), 503


# =============================================================================
# AGENDAMENTO PÚBLICO (lead acessa sem login)
# =============================================================================

def _get_agenda_token(schema, lead_id):
    """Gera ou retorna token único para agendamento do lead."""
    conn = _conn(schema)
    c = conn.cursor()
    c.execute('SELECT agenda_token FROM empresas WHERE id=%s', (lead_id,))
    row = c.fetchone()
    if row and row.get('agenda_token'):
        conn.close()
        return row['agenda_token']
    token = secrets.token_urlsafe(16)
    c.execute('UPDATE empresas SET agenda_token=%s WHERE id=%s',
              (token, lead_id))
    conn.commit()
    conn.close()
    return token


def _get_email_track_token(schema, lead_id):
    """Gera ou retorna token de tracking de email para o lead."""
    conn = _conn(schema)
    c = conn.cursor()
    try:
        c.execute('SELECT email_track_token FROM empresas WHERE id=%s', (lead_id,))
        row = c.fetchone()
        if row and row.get('email_track_token'):
            conn.close()
            return row['email_track_token']
    except Exception:
        conn.rollback()
        try:
            c.execute("ALTER TABLE empresas ADD COLUMN IF NOT EXISTS email_track_token TEXT")
            conn.commit()
        except Exception:
            conn.rollback()
    token = secrets.token_urlsafe(16)
    try:
        c.execute('UPDATE empresas SET email_track_token=%s WHERE id=%s',
                  (token, lead_id))
        conn.commit()
    except Exception:
        conn.rollback()
    conn.close()
    return token


def _find_lead_by_email_token(token):
    """Busca lead e schema pelo token de tracking de email."""
    if not DATABASE_URL or not token:
        return None, None
    conn = None
    try:
        conn = psycopg2.connect(
            DATABASE_URL,
            cursor_factory=psycopg2.extras.RealDictCursor)
        c = conn.cursor()
        c.execute('SELECT id, schema_name FROM users')
        users = c.fetchall()
        conn.close()
        conn = None
        for u in users:
            sch = u.get('schema_name')
            if not sch:
                continue
            conn2 = None
            try:
                conn2 = _conn(sch)
                c2 = conn2.cursor()
                c2.execute(
                    'SELECT id FROM empresas WHERE email_track_token=%s',
                    (token,))
                row = c2.fetchone()
                if row:
                    return sch, row['id']
            except Exception:
                pass
            finally:
                if conn2:
                    try:
                        conn2.close()
                    except Exception:
                        pass
    except Exception:
        pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    return None, None


def _inject_tracking_pixel(html, track_url):
    """Injeta pixel de tracking antes do </body>."""
    pixel = (f'<img src="{track_url}" width="1" height="1" '
             f'style="display:block;width:1px;height:1px;border:0" alt="">')
    if '</body>' in html:
        return html.replace('</body>', pixel + '</body>')
    return html + pixel


# ── Email Tracking Endpoints (públicos, sem auth) ──

@app.route('/t/test')
@login_required
def email_track_test():
    """Diagnóstico do tracking — protegido, só admin/logado vê."""
    base = os.environ.get('BASE_URL', request.host_url.rstrip('/'))
    base_https = base.replace('http://', 'https://')
    return jsonify({
        'ok': True,
        'base_url_final': base_https,
        'pixel_example': f'{base_https}/t/TEST_TOKEN/open.png',
        'scheme': request.scheme,
    })

@app.route('/t/<token>/open.png')
def email_track_open(token):
    """Pixel 1x1 — registra abertura de email."""
    schema, lead_id = _find_lead_by_email_token(token)
    if schema and lead_id:
        try:
            conn = _conn(schema)
            c = conn.cursor()
            c.execute("""UPDATE empresas
                SET email_aberto = COALESCE(email_aberto, NOW())
                WHERE id = %s""", (lead_id,))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f'track/open: {e}')
    import base64
    pixel = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVQI12NgAAIABQAB'
        'Nl7BcQAAAABJRU5ErkJggg==')
    resp = make_response(pixel)
    resp.headers['Content-Type'] = 'image/png'
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    return resp


@app.route('/t/<token>/click')
def email_track_click(token):
    """Redireciona para o link de agendamento, registra clique."""
    schema, lead_id = _find_lead_by_email_token(token)
    redirect_url = request.args.get('url', '/')
    # Anti-open-redirect: só permitir URLs internas ou do próprio domínio
    parsed = _urlparse(redirect_url)
    if parsed.netloc and parsed.netloc not in ('turbovenda.com.br', request.host):
        redirect_url = '/'
    if schema and lead_id:
        try:
            conn = _conn(schema)
            c = conn.cursor()
            c.execute("""UPDATE empresas
                SET email_clicado = COALESCE(email_clicado, NOW()),
                    email_aberto = COALESCE(email_aberto, NOW())
                WHERE id = %s""", (lead_id,))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f'track/click: {e}')
    return redirect(redirect_url)


SVIX_TOLERANCIA_S = 300   # aviso com horário fora de ±5 min é recusado (reenvio de aviso antigo)


def _svix_valido(segredo, msg_id, ts, assinaturas, corpo, agora=None):
    """Confere a assinatura do Resend (padrão Svix): HMAC-SHA256 de
    'id.timestamp.corpo' com o segredo whsec_, e o horário dentro da tolerância."""
    import base64
    try:
        ts_int = int(ts)
    except (TypeError, ValueError):
        return False
    if abs((agora if agora is not None else time.time()) - ts_int) > SVIX_TOLERANCIA_S:
        return False
    try:
        chave = base64.b64decode(segredo.split('_')[-1] if '_' in segredo else segredo)
    except Exception:
        return False
    esperado = base64.b64encode(
        _hmac.new(chave, f'{msg_id}.{ts}.{corpo}'.encode(), 'sha256').digest()).decode()
    recebidas = [s.split(',')[-1] for s in (assinaturas or '').split(' ') if s]
    return any(_igual(esperado, s) for s in recebidas)


@app.route('/webhook/email', methods=['POST'])
def webhook_email():
    """Webhook do Resend para eventos de email (bounce, complaint, etc)."""
    # Verificar assinatura do Resend (svix-signature)
    # Fail-closed: se RESEND_WEBHOOK_SECRET nao estiver configurado, rejeita
    resend_wh_secret = os.environ.get('RESEND_WEBHOOK_SECRET', '')
    if not resend_wh_secret:
        logger.warning("[EMAIL] RESEND_WEBHOOK_SECRET nao configurado — webhook rejeitado")
        return jsonify({'error': 'webhook not configured'}), 403
    svix_sig = request.headers.get('svix-signature', '')
    svix_ts = request.headers.get('svix-timestamp', '')
    svix_id = request.headers.get('svix-id', '')
    if not svix_sig or not svix_ts:
        return jsonify({'error': 'missing signature'}), 401
    body = request.get_data(as_text=True)
    if not _svix_valido(resend_wh_secret, svix_id, svix_ts, svix_sig, body):
        logger.error('Webhook assinatura invalida ou fora do horario')
        return jsonify({'error': 'invalid signature'}), 401

    data = request.get_json(silent=True) or {}
    event_type = data.get('type', '')
    payload = data.get('data', {})
    to_email = ''
    if isinstance(payload.get('to'), list) and payload['to']:
        to_email = payload['to'][0]
    elif isinstance(payload.get('to'), str):
        to_email = payload['to']
    to_email = (to_email or '').strip()
    logger.info(f'webhook {event_type} to={to_email}')
    if event_type in ('email.bounced', 'email.complained') and to_email:
        conn = None
        try:
            conn = psycopg2.connect(
                DATABASE_URL,
                cursor_factory=psycopg2.extras.RealDictCursor)
            c = conn.cursor()
            # endereço que volta ou reclama não recebe mais e-mail de marketing
            # do TurboVenda (protege a reputação do domínio de envio)
            c.execute('UPDATE users SET emails_marketing_off = TRUE '
                      'WHERE LOWER(email) = LOWER(%s)', (to_email,))
            conn.commit()
            c.execute('SELECT id, schema_name FROM users')
            users = c.fetchall()
            conn.close()
            conn = None
            # todos os clientes: o domínio de envio é o mesmo, então um endereço
            # que voltou ou reclamou não deve ser contatado por nenhum deles
            for sch in sorted({u.get('schema_name') for u in users if u.get('schema_name')}):
                conn2 = None
                try:
                    conn2 = _conn(sch)
                    c2 = conn2.cursor()
                    bounce_status = 'bounce' if 'bounce' in event_type else 'spam'
                    c2.execute(
                        "UPDATE empresas SET status = %s "
                        "WHERE LOWER(email) = LOWER(%s) AND status IN ('novo','contactada')",
                        (bounce_status, to_email))
                    conn2.commit()
                except Exception:
                    pass
                finally:
                    if conn2:
                        try:
                            conn2.close()
                        except Exception:
                            pass
        except Exception as e:
            logger.error(f'webhook erro: {e}')
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
    return jsonify({'ok': True})


def _busca_ddg(query, num=10):
    """Busca gratuita via DuckDuckGo HTML (sem API key). Mesmo formato
    de resultado do Serper: [{'link','title','snippet'}]."""
    import requests as http
    import html as _html
    import urllib.parse as _up
    try:
        r = http.get(
            'https://html.duckduckgo.com/html/',
            params={'q': query, 'kl': 'br-pt'},
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; '
                     'x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                     'Chrome/120.0 Safari/537.36'},
            timeout=15)
        if r.status_code != 200:
            return []
        txt = r.text
    except Exception:
        return []
    results = []
    for m in re.finditer(
            r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            txt, re.S):
        href = m.group(1)
        title = re.sub(r'<[^>]+>', '', m.group(2)).strip()
        if 'uddg=' in href:
            mm = re.search(r'uddg=([^&]+)', href)
            if mm:
                try:
                    href = _up.unquote(mm.group(1))
                except Exception:
                    pass
        results.append({'link': _html.unescape(href),
                        'title': _html.unescape(title), 'snippet': ''})
        if len(results) >= num:
            break
    snips = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', txt, re.S)
    for i, s in enumerate(snips):
        if i < len(results):
            results[i]['snippet'] = _html.unescape(
                re.sub(r'<[^>]+>', '', s).strip())
    return results


def _busca_brave(schema, query, num=10):
    """Busca via Brave Search API. Grátis 2k/mês. Chave do Config
    (brave_api_key) ou env BRAVE_API_KEY."""
    import requests as http
    key = ''
    try:
        key = (get_bot_config(schema) or {}).get('brave_api_key') or ''
    except Exception:
        key = ''
    key = key or os.environ.get('BRAVE_API_KEY', '')
    if not key:
        return []
    try:
        r = http.get(
            'https://api.search.brave.com/res/v1/web/search',
            headers={'X-Subscription-Token': key,
                     'Accept': 'application/json'},
            params={'q': query, 'country': 'br', 'count': num},
            timeout=15)
        if r.status_code != 200:
            return []
        web = (r.json().get('web') or {}).get('results') or []
        return [{'link': it.get('url', ''), 'title': it.get('title', ''),
                 'snippet': it.get('description', '')} for it in web]
    except Exception:
        return []


def _busca_google_cse(schema, query, num=10):
    """Busca via Google Custom Search JSON API. Grátis 100/dia, sem cartão.
    Chave/cx do Config ou env GOOGLE_CSE_KEY / GOOGLE_CSE_CX."""
    import requests as http
    key = cx = ''
    try:
        cfg = get_bot_config(schema) or {}
        key = cfg.get('google_cse_key') or ''
        cx = cfg.get('google_cse_cx') or ''
    except Exception:
        key = cx = ''
    key = key or os.environ.get('GOOGLE_CSE_KEY', '')
    cx = cx or os.environ.get('GOOGLE_CSE_CX', '')
    if not key or not cx:
        return []
    try:
        r = http.get(
            'https://www.googleapis.com/customsearch/v1',
            params={'key': key, 'cx': cx, 'q': query, 'gl': 'br',
                    'num': min(num, 10)},
            timeout=15)
        if r.status_code != 200:
            return []
        items = r.json().get('items') or []
        return [{'link': it.get('link', ''), 'title': it.get('title', ''),
                 'snippet': it.get('snippet', '')} for it in items]
    except Exception:
        return []


def _busca_serper(schema, query, num=10):
    """Busca via Serper.dev. Chave do Config ou env SERPER_API_KEY."""
    import requests as http
    key = ''
    try:
        key = (get_bot_config(schema) or {}).get('serper_api_key') or ''
    except Exception:
        key = ''
    key = key or os.environ.get('SERPER_API_KEY', '')
    if not key:
        return []
    try:
        r = http.post(
            'https://google.serper.dev/search',
            headers={'X-API-KEY': key, 'Content-Type': 'application/json'},
            json={'q': query, 'gl': 'br', 'hl': 'pt-br', 'num': num},
            timeout=15)
        if r.status_code != 200:
            return []
        return [{'link': it.get('link', ''), 'title': it.get('title', ''),
                 'snippet': it.get('snippet', '')}
                for it in (r.json().get('organic') or [])]
    except Exception:
        return []


def _serper_search(schema, query, num=10):
    """Busca web multi-provedor (tudo automático no servidor). Tenta, em
    ordem, os provedores configurados por ENV/Config e cai no DuckDuckGo
    como último recurso. Retorna {'ok', 'results', 'fonte'}.
    Basta UMA chave no ambiente: BRAVE_API_KEY (recomendado, grátis) ou
    SERPER_API_KEY ou GOOGLE_CSE_KEY+GOOGLE_CSE_CX."""
    provedores = [
        ('serper', lambda: _busca_serper(schema, query, num)),
        ('brave', lambda: _busca_brave(schema, query, num)),
        ('google_cse', lambda: _busca_google_cse(schema, query, num)),
        ('duckduckgo', lambda: _busca_ddg(query, num)),
    ]
    for fonte, fn in provedores:
        try:
            res = fn()
        except Exception:
            res = []
        if res:
            return {'ok': True, 'results': res, 'fonte': fonte}
    return {'ok': False, 'sem_provedor': True,
            'error': 'Busca não configurada: em Config → "Busca automática" '
                     'preencha o Google (grátis, sem cartão) ou o Brave para '
                     'descobrir CNPJ automaticamente.',
            'results': []}


_CNPJ_RE = re.compile(r'\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}')
# Termos genéricos ignorados na conferência de nome
_NOME_STOP = {
    'LTDA', 'ME', 'EPP', 'EIRELI', 'SA', 'S', 'A', 'CIA', 'LIMITADA',
    'EMPRESA', 'GRUPO', 'COMERCIO', 'COMERCIAL', 'INDUSTRIA', 'INDUSTRIAL',
    'IND', 'COM', 'SERVICOS', 'SERVICO', 'E', 'DE', 'DA', 'DO', 'DAS',
    'DOS', 'EM', 'DISTRIBUIDORA', 'REPRESENTACOES', 'EIRELLI',
}


def _cnpj_valido(d):
    """Valida os dígitos verificadores do CNPJ (garante que não é lixo)."""
    if len(d) != 14 or len(set(d)) == 1:
        return False
    w1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    w2 = [6] + w1
    s1 = sum(int(d[i]) * w1[i] for i in range(12))
    r1 = s1 % 11
    dv1 = 0 if r1 < 2 else 11 - r1
    if dv1 != int(d[12]):
        return False
    s2 = sum(int(d[i]) * w2[i] for i in range(13))
    r2 = s2 % 11
    dv2 = 0 if r2 < 2 else 11 - r2
    return dv2 == int(d[13])


def _tokens_nome(s):
    import unicodedata
    s = (s or '').upper()
    s = ''.join(ch for ch in unicodedata.normalize('NFKD', s)
                if not unicodedata.combining(ch))
    s = re.sub(r'[^A-Z0-9 ]', ' ', s)
    return [t for t in s.split() if len(t) > 1 and t not in _NOME_STOP]


def _nome_confere(nome_lead, *oficiais):
    """True se o nome do lead bate com a razão social/fantasia da Receita."""
    t_lead = set(_tokens_nome(nome_lead))
    if not t_lead:
        return False
    minimo = max(1, round(len(t_lead) * 0.5))
    for of in oficiais:
        t_of = set(_tokens_nome(of))
        if t_of and len(t_lead & t_of) >= minimo:
            return True
    return False


def _descobrir_cnpj(schema, lead_id):
    """Descobre o CNPJ do lead via Serper e VALIDA antes de salvar:
    1) dígito verificador do CNPJ; 2) nome confere com a Receita."""
    import time
    import requests as http
    conn = _conn(schema)
    c = conn.cursor()
    c.execute('SELECT nome_fantasia, razao_social, cidade, estado, cnpj '
              'FROM empresas WHERE id=%s', (lead_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return {'ok': False, 'error': 'Lead não encontrado'}
    if row.get('cnpj'):
        conn.close()
        return {'ok': True, 'cnpj': row['cnpj'], 'ja_tinha': True}
    nome = row.get('nome_fantasia') or row.get('razao_social') or ''
    if not nome:
        conn.close()
        return {'ok': False, 'error': 'Lead sem nome'}
    cidade = row.get('cidade') or ''
    local = ' '.join(x for x in [cidade, row.get('estado')] if x)
    conn.close()
    res = _serper_search(schema, f'{nome} {local} CNPJ'.strip(), num=10)
    if not res['ok']:
        return res
    # 1) Coleta candidatos com dígito verificador válido (ordem dos results)
    candidatos = []
    for item in res['results']:
        blob = ' '.join([item.get('title', ''), item.get('snippet', ''),
                         item.get('link', '')])
        for m in _CNPJ_RE.finditer(blob):
            digits = ''.join(ch for ch in m.group(0) if ch.isdigit())
            if len(digits) == 14 and _cnpj_valido(digits) \
                    and digits not in candidatos:
                candidatos.append(digits)
    if not candidatos:
        return {'ok': False, 'error': 'Nenhum CNPJ válido encontrado na busca'}
    # 2) Valida nome contra a Receita (BrasilAPI) — só salva se conferir
    sugerido = None
    for digits in candidatos[:6]:
        try:
            rr = http.get(
                f'https://brasilapi.com.br/api/cnpj/v1/{digits}', timeout=10)
            if rr.status_code != 200:
                time.sleep(0.3)
                continue
            dd = rr.json()
        except Exception:
            continue
        cidade_ok = (not cidade) or (
            (dd.get('municipio') or '').upper().strip()
            == cidade.upper().strip())
        if _nome_confere(nome, dd.get('razao_social'),
                         dd.get('nome_fantasia')) and cidade_ok:
            cnpj_fmt = (f'{digits[:2]}.{digits[2:5]}.{digits[5:8]}/'
                        f'{digits[8:12]}-{digits[12:]}')
            conn = _conn(schema)
            c = conn.cursor()
            try:
                c.execute('UPDATE empresas SET cnpj=%s WHERE id=%s',
                          (cnpj_fmt, lead_id))
                conn.commit()
                conn.close()
                return {'ok': True, 'cnpj': cnpj_fmt,
                        'validado': True,
                        'razao_social': dd.get('razao_social')}
            except Exception:
                conn.rollback()
                conn.close()
                return {'ok': False, 'error': 'CNPJ já existe em outro lead'}
        if not sugerido:
            sugerido = (f'{digits[:2]}.{digits[2:5]}.{digits[5:8]}/'
                        f'{digits[8:12]}-{digits[12:]}')
        time.sleep(0.3)
    return {'ok': False,
            'error': 'CNPJ encontrado não confere com o nome — '
                     'revise manualmente',
            'cnpj_sugerido': sugerido}


def _enriquecer_cnpj(schema, lead_id):
    """Enriquece dados do lead via BrasilAPI (CNPJ)."""
    import requests as http
    try:
        conn = _conn(schema)
        c = conn.cursor()
        # Garante colunas que o enrich escreve (tenants antigos podem não ter)
        for stmt in (
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS razao_social TEXT",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS natureza_juridica TEXT",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS situacao_cadastral "
            "TEXT",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS enriquecido BOOLEAN "
            "DEFAULT FALSE",
            "ALTER TABLE empresas ADD COLUMN IF NOT EXISTS enriquecido_em "
            "TIMESTAMP",
            "ALTER TABLE contatos ADD COLUMN IF NOT EXISTS instagram TEXT",
            "ALTER TABLE contatos ADD COLUMN IF NOT EXISTS fonte TEXT",
        ):
            try:
                c.execute(stmt)
                conn.commit()
            except Exception:
                conn.rollback()
        c.execute('SELECT cnpj FROM empresas WHERE id = %s', (lead_id,))
        row = c.fetchone()
        if not row or not row.get('cnpj'):
            conn.close()
            return {'ok': False, 'error': 'Lead sem CNPJ'}
        cnpj_digits = ''.join(ch for ch in row['cnpj'] if ch.isdigit())
        if len(cnpj_digits) != 14:
            conn.close()
            return {'ok': False, 'error': 'CNPJ invalido'}
        r = http.get(f'https://brasilapi.com.br/api/cnpj/v1/{cnpj_digits}', timeout=10)
        if r.status_code != 200:
            conn.close()
            return {'ok': False, 'error': f'BrasilAPI retornou {r.status_code}'}
        d = r.json()
        razao = d.get('razao_social', '')
        fantasia = d.get('nome_fantasia', '')
        porte = d.get('porte', '')
        natureza = d.get('descricao_natureza_juridica', '')
        situacao = d.get('descricao_situacao_cadastral', '')
        logr = d.get('logradouro', '')
        num = d.get('numero', '')
        compl = d.get('complemento', '')
        bairro = d.get('bairro', '')
        mun = d.get('municipio', '')
        uf = d.get('uf', '')
        endereco = f'{logr}, {num}'.strip(', ')
        if compl:
            endereco += f' - {compl}'
        if bairro:
            endereco += f', {bairro}'
        c.execute("""UPDATE empresas SET
            razao_social = COALESCE(NULLIF(razao_social,''), %s),
            nome_fantasia = COALESCE(NULLIF(nome_fantasia,''), %s),
            porte = %s, natureza_juridica = %s, situacao_cadastral = %s,
            endereco = COALESCE(NULLIF(endereco,''), %s),
            cidade = COALESCE(NULLIF(cidade,''), %s),
            estado = COALESCE(NULLIF(estado,''), %s),
            enriquecido = TRUE, enriquecido_em = NOW()
            WHERE id = %s""",
            (razao, fantasia, porte, natureza, situacao,
             endereco, mun, uf, lead_id))
        # Sócios (QSA) -> cadastra o sócio-administrador como decisor
        socio_nome = None
        qsa = d.get('qsa') or []
        if qsa:
            adm = next(
                (s for s in qsa
                 if 'ADMIN' in (s.get('qualificacao_socio') or '').upper()),
                None)
            socio = adm or qsa[0]
            socio_nome = (socio.get('nome_socio') or '').strip()
            cargo = (socio.get('qualificacao_socio') or 'Sócio').strip()
            if socio_nome:
                c.execute(
                    'SELECT id FROM contatos WHERE empresa_id=%s '
                    'AND decisor=1 LIMIT 1', (lead_id,))
                if not c.fetchone():
                    c.execute(
                        "INSERT INTO contatos "
                        "(empresa_id, nome, cargo, decisor, fonte) "
                        "VALUES (%s, %s, %s, 1, 'qsa')",
                        (lead_id, socio_nome, cargo))
        c.execute("""INSERT INTO atividades (empresa_id, tipo, descricao)
            VALUES (%s, 'enriquecimento', %s)""",
            (lead_id, f'CNPJ enriquecido: {razao} | {porte} | {situacao}'
             + (f' | Sócio: {socio_nome}' if socio_nome else '')))
        conn.commit()
        conn.close()
        return {'ok': True, 'razao_social': razao, 'porte': porte,
                'cidade': mun, 'estado': uf, 'situacao': situacao,
                'socio': socio_nome}
    except Exception as e:
        logger.exception('agendar'); return {'ok': False, 'error': 'Erro interno'}


def _get_link_agenda(schema, lead_id):
    """Retorna URL pública de agendamento para o lead."""
    token = _get_agenda_token(schema, lead_id)
    base = os.environ.get('BASE_URL', request.host_url.rstrip('/'))
    return f'{base}/agendar/{token}'


def _find_lead_by_token(token):
    """Busca lead e schema pelo token de agendamento."""
    if not DATABASE_URL or not token:
        return None, None
    conn = None
    try:
        conn = psycopg2.connect(
            DATABASE_URL,
            cursor_factory=psycopg2.extras.RealDictCursor)
        c = conn.cursor()
        c.execute('SELECT id, schema_name FROM users')
        users = c.fetchall()
        conn.close()
        conn = None
        for u in users:
            sch = u.get('schema_name')
            if not sch:
                continue
            conn2 = None
            try:
                conn2 = _conn(sch)
                c2 = conn2.cursor()
                c2.execute(
                    'SELECT * FROM empresas WHERE agenda_token=%s',
                    (token,))
                lead = c2.fetchone()
                if lead:
                    return dict(lead), sch
            except Exception:
                continue
            finally:
                if conn2:
                    try:
                        conn2.close()
                    except Exception:
                        pass
    except Exception:
        pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    return None, None


def _horarios_disponiveis(schema, data_str):
    """Retorna horários disponíveis para uma data (YYYY-MM-DD)."""
    cfg = get_bot_config(schema)
    h_ini = cfg.get('horario_inicio', 9) or 9
    h_fim = cfg.get('horario_fim', 18) or 18
    duracao = cfg.get('duracao_reuniao', 30) or 30
    dias_ok = str(cfg.get('dias_semana', '1,2,3,4,5') or '1,2,3,4,5')

    from datetime import datetime, timedelta
    dt = datetime.strptime(data_str, '%Y-%m-%d')
    # weekday: 0=seg, 6=dom — mas isoweekday: 1=seg, 7=dom
    if str(dt.isoweekday()) not in dias_ok:
        return []

    # Busca eventos já agendados nesse dia
    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute(
            "SELECT data_inicio, data_fim FROM agenda "
            "WHERE data_inicio::date = %s AND concluido = FALSE",
            (data_str,))
        ocupados = []
        for r in c.fetchall():
            ini = r['data_inicio']
            fim = r['data_fim'] or (ini + timedelta(minutes=duracao))
            ocupados.append((ini, fim))
        conn.close()
    except Exception:
        ocupados = []

    # Gera slots
    slots = []
    hora = dt.replace(hour=int(h_ini), minute=0, second=0)
    fim_dia = dt.replace(hour=int(h_fim), minute=0, second=0)
    now = datetime.now()

    while hora + timedelta(minutes=duracao) <= fim_dia:
        if hora > now:  # só horários futuros
            conflito = False
            slot_fim = hora + timedelta(minutes=duracao)
            for oc_ini, oc_fim in ocupados:
                if hora < oc_fim and slot_fim > oc_ini:
                    conflito = True
                    break
            if not conflito:
                slots.append(hora.strftime('%H:%M'))
        hora += timedelta(minutes=duracao)
    return slots


@app.route('/agendar/<token>')
@limiter.limit("30 per minute", key_func=_ip_cliente)  # cada acesso varre todos os clientes
def pagina_agendar(token):
    lead, schema = _find_lead_by_token(token)
    if not lead:
        return '<h2>Link inválido ou expirado</h2>', 404
    cfg = get_bot_config(schema)
    empresa = cfg.get('empresa_nome', 'Empresa')
    return render_template('agendar.html',
                           token=token,
                           empresa=empresa,
                           lead_nome=lead.get('nome_fantasia', ''))


@app.route('/api/agendar/<token>/slots')
@limiter.limit("30 per minute", key_func=_ip_cliente)  # cada acesso varre todos os clientes
def api_agenda_slots(token):
    lead, schema = _find_lead_by_token(token)
    if not lead:
        return jsonify({'error': 'token inválido'}), 404
    data = request.args.get('data')
    if not data:
        return jsonify({'error': 'data obrigatória (YYYY-MM-DD)'}), 400
    slots = _horarios_disponiveis(schema, data)
    return jsonify({'slots': slots, 'data': data})


@app.route('/api/agendar/<token>/confirmar', methods=['POST'])
@limiter.limit("30 per minute", key_func=_ip_cliente)  # cada acesso varre todos os clientes
def api_agenda_confirmar(token):
    lead, schema = _find_lead_by_token(token)
    if not lead:
        return jsonify({'error': 'token inválido'}), 404
    data = request.get_json(silent=True) or {}
    data_str = data.get('data')
    hora_str = data.get('hora')
    if not data_str or not hora_str:
        return jsonify({'error': 'data e hora obrigatórios'}), 400

    from datetime import datetime, timedelta
    cfg = get_bot_config(schema)
    duracao = cfg.get('duracao_reuniao', 30) or 30

    # Verifica disponibilidade
    slots = _horarios_disponiveis(schema, data_str)
    if hora_str not in slots:
        return jsonify({'error': 'Horário não disponível'}), 409

    dt_inicio = datetime.strptime(f'{data_str} {hora_str}', '%Y-%m-%d %H:%M')
    dt_fim = dt_inicio + timedelta(minutes=duracao)
    nome = lead.get('nome_fantasia', 'Lead')

    try:
        conn = _conn(schema)
        c = conn.cursor()
        c.execute("""INSERT INTO agenda
            (empresa_id, titulo, data_inicio, data_fim, tipo)
            VALUES (%s, %s, %s, %s, 'reuniao') RETURNING id""",
            (lead['id'], f'Reunião — {nome}',
             dt_inicio, dt_fim))
        evt_id = c.fetchone()['id']
        # Auto-mover para qualificado
        c.execute("""UPDATE empresas SET status =
            CASE WHEN status IN ('novo','contactada','respondeu')
            THEN 'qualificado' ELSE status END
            WHERE id = %s""", (lead['id'],))
        c.execute("""INSERT INTO atividades
            (empresa_id, tipo, descricao)
            VALUES (%s, 'reuniao', %s)""",
            (lead['id'],
             f'Reunião agendada pelo lead: {data_str} {hora_str}'))
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'id': evt_id,
                        'data': data_str, 'hora': hora_str})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/<bot>/lead/<int:lead_id>/link-agenda')
@login_required
def api_lead_link_agenda(bot, lead_id):
    """Retorna link de agendamento para um lead específico."""
    schema = _get_schema()
    link = _get_link_agenda(schema, lead_id)
    return jsonify({'link': link})


# =============================================================================
# MERCADO PAGO — PAGAMENTOS
# =============================================================================

MP_ACCESS_TOKEN = os.environ.get('MP_ACCESS_TOKEN', '')
MP_PUBLIC_KEY = os.environ.get('MP_PUBLIC_KEY', '')
MP_PLANOS = {
    'starter': {
        'nome': 'TurboVenda Starter',
        'valor': 97.00,
        'descricao': 'Até 500 leads + Busca IA + Email + Pipeline',
    },
    'pro': {
        'nome': 'TurboVenda Pro',
        'valor': 297.00,
        'descricao': 'Leads ilimitados + IA 24/7 + Email + WhatsApp + Sequências',
    },
}


_MP_BASE = os.environ.get('BASE_URL', '').rstrip('/') or 'https://www.turbovenda.com.br'
_MP_TRAVA = 7700504   # pg advisory lock da conciliação (funil 7700501, medição 7700502)


def _mp_consultar(payment_id):
    """O pagamento como o Mercado Pago vê (fonte da verdade da compra)."""
    import requests as http
    r = http.get(f'https://api.mercadopago.com/v1/payments/{int(payment_id)}',
                 headers={'Authorization': f'Bearer {MP_ACCESS_TOKEN}'}, timeout=10)
    return r.json() if r.status_code == 200 else None


def _mp_dono(pay):
    """(user_id, plano) gravados por nós na criação do pagamento: metadata,
    ou external_reference "user_<id>_<plano>" do checkout. Sem plano conhecido,
    deduz pelo valor; sem nada, (None, None)."""
    meta = pay.get('metadata') or {}
    uid, plano = meta.get('user_id'), meta.get('plano')
    ref = pay.get('external_reference') or ''
    if not uid and ref.startswith('user_'):
        partes = ref.split('_')
        uid = partes[1] if len(partes) > 1 else None
        plano = plano or (partes[2] if len(partes) > 2 else None)
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return None, None
    if plano not in MP_PLANOS:
        valor = float(pay.get('transaction_amount') or 0)
        plano = next((k for k, p in MP_PLANOS.items() if abs(p['valor'] - valor) < 0.01), None)
    return uid, plano


def _mp_aplicar(pay, uid_esperado=None, assinatura_id=None):
    """Grava o pagamento e, se aprovado, libera o plano UMA vez (aplicado_em).
    Os 30 dias contam do fim do plano pago em vigor (renovação antecipada não
    perde dias) ou de agora, se estava no teste ou vencido. Usado pelo webhook,
    pela tela do Pix, pela volta do checkout e pela conciliação. → (status, plano)

    Cobrança da assinatura do teste com cartão (assinatura_cartao.py): o dono
    e o valor combinado vêm da assinatura gravada na conta (users.mp_assinatura_id),
    não da metadata, que a cobrança automática não carrega."""
    uid, plano = _mp_dono(pay)
    status = str(pay.get('status') or '')
    sid = assinatura_id or _cartao.subscription_id(pay)
    conn = _conn()
    try:
        c = conn.cursor()
        assinatura = None
        if sid:
            c.execute('SELECT id, mp_assinatura_valor FROM users WHERE mp_assinatura_id = %s', (str(sid),))
            r = c.fetchone()
            if r and (not uid or uid == r['id']):
                assinatura = {'uid': r['id'], 'valor': r['mp_assinatura_valor'], 'id': str(sid)}
                uid, plano = r['id'], _cartao.PLANO
        if not uid or (uid_esperado is not None and uid != int(uid_esperado)):
            return status, None
        valor = float(pay.get('transaction_amount') or 0)
        c.execute("""INSERT INTO pagamentos (user_id, mp_payment_id, status, valor, plano)
                     VALUES (%s,%s,%s,%s,%s)
                     ON CONFLICT (mp_payment_id) DO UPDATE SET status = EXCLUDED.status""",
                  (uid, str(pay.get('id')), status, valor, plano))
        ativou, minimo = False, None
        if status == 'approved' and plano in MP_PLANOS:
            # 1º mês pela metade (oferta.py) só vale para quem nunca teve um plano liberado
            c.execute("""SELECT 1 AS x FROM pagamentos WHERE user_id = %s AND aplicado_em IS NOT NULL
                         AND mp_payment_id <> %s LIMIT 1""", (uid, str(pay.get('id'))))
            minimo = _oferta.valor_minimo(MP_PLANOS[plano]['valor'], pay.get('metadata'), bool(c.fetchone()))
            if (assinatura and assinatura['valor'] is not None
                    and _cartao.valor_aceito(valor, assinatura['valor'])):
                minimo = min(minimo, float(assinatura['valor']) - 0.01)
        if minimo is not None and valor >= minimo:
            c.execute("UPDATE pagamentos SET aplicado_em = NOW() WHERE mp_payment_id = %s "
                      "AND aplicado_em IS NULL RETURNING id", (str(pay.get('id')),))
            if c.fetchone():
                c.execute("""UPDATE users SET plano = %s, plano_expira =
                               CASE WHEN plano = 'trial' OR plano_expira IS NULL OR plano_expira < NOW()
                                    THEN NOW() ELSE plano_expira END + INTERVAL '30 days'
                             WHERE id = %s""", (plano, uid))
                ativou = True
        conn.commit()
    finally:
        conn.close()
    if ativou:
        logger.info(f"MP: user {uid} -> plano {plano} (payment {pay.get('id')})")
        extra = {'assinatura': 1} if assinatura else {}
        _evento('payment_succeeded', uid, plano=plano, valor=valor,
                metodo=str(pay.get('payment_method_id') or ''), payment_id=str(pay.get('id')), **extra)
        if assinatura and valor < MP_PLANOS[plano]['valor'] - 0.01:
            # 1º mês pela metade feito: as próximas cobranças voltam ao preço cheio
            threading.Thread(target=_mp_assinatura_preco_cheio, args=(uid, assinatura['id'], plano),
                             daemon=True).start()
        if _ga4_compra:   # compra no GA4 sai do servidor, nunca do navegador
            threading.Thread(target=_ga4_compra, args=(uid, valor, plano, pay.get('id')), daemon=True).start()
    return status, plano


def _mp_conciliar():
    """Pix pago depois que a pessoa fechou a tela (ou sem webhook):
    pergunta ao Mercado Pago pelos pendentes dos últimos 5 dias."""
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute('SELECT pg_try_advisory_lock(%s) AS ok', (_MP_TRAVA,))
        if not c.fetchone()['ok']:
            return 0
        try:
            c.execute("""SELECT mp_payment_id FROM pagamentos
                         WHERE criado_em > NOW() - INTERVAL '5 days'
                           AND (status IN ('pending', 'in_process', 'authorized')
                                OR (status = 'approved' AND aplicado_em IS NULL))""")
            ids = [r['mp_payment_id'] for r in c.fetchall()]
        finally:
            c.execute('SELECT pg_advisory_unlock(%s)', (_MP_TRAVA,))
            conn.commit()
    finally:
        conn.close()
    for pid in ids:
        try:
            pay = _mp_consultar(pid)
            if pay:
                _mp_aplicar(pay)
        except Exception:
            logger.exception(f'MP: conciliação do pagamento {pid}')
    return len(ids)


def _mp_conciliar_loop():
    time.sleep(120)
    while True:
        try:
            _mp_conciliar()
        except Exception:
            logger.exception('MP: conciliação falhou')
        try:
            _premiar_indicacoes()
        except Exception:
            logger.exception('indicação: prêmio falhou')
        time.sleep(600)


if DATABASE_URL and MP_ACCESS_TOKEN and os.environ.get('RAILWAY_ENVIRONMENT_ID'):
    threading.Thread(target=_mp_conciliar_loop, daemon=True).start()


def _ja_pagou(uid):
    """Algum plano já foi liberado por pagamento para esta conta?"""
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute('SELECT 1 AS x FROM pagamentos WHERE user_id = %s AND aplicado_em IS NOT NULL LIMIT 1', (uid,))
        return bool(c.fetchone())
    finally:
        conn.close()


def _preco_para(uid, plano_id):
    """(valor cobrado agora, é a oferta do 1º mês?). Definido só no servidor."""
    primeira = not _ja_pagou(uid)
    return _oferta.preco(MP_PLANOS[plano_id]['valor'], primeira), primeira


def _mp_metadata(uid, plano_id, primeira, origem=''):
    meta = {'user_id': uid, 'plano': plano_id, 'origem': (origem or '')[:40]}
    if primeira:
        meta['oferta'] = _oferta.CODIGO_OFERTA
    return meta


def _mp_criar_pix(user, plano_id, origem=''):
    """Cria o Pix no Mercado Pago com o preço do servidor → (http, corpo)."""
    import requests as http
    valor, primeira = _preco_para(user['id'], plano_id)
    _evento('checkout_started', user['id'], plano=plano_id, metodo='pix', origem=origem, valor=valor)
    r = http.post(
        'https://api.mercadopago.com/v1/payments',
        headers={
            'Authorization': f'Bearer {MP_ACCESS_TOKEN}',
            'Content-Type': 'application/json',
            # Chave única por tentativa: a fixa por cliente+plano fazia o MP
            # devolver a cobrança anterior (já vencida) na 2ª tentativa
            'X-Idempotency-Key': f"pix_{user['id']}_{plano_id}_{secrets.token_hex(8)}",
        },
        json={
            'transaction_amount': valor,
            'description': MP_PLANOS[plano_id]['nome'] + (' (1º mês)' if primeira else ''),
            'payment_method_id': 'pix',
            'payer': {'email': user['email']},
            'external_reference': f"user_{user['id']}_{plano_id}",
            'notification_url': f'{_MP_BASE}/webhook/mercadopago',
            'metadata': _mp_metadata(user['id'], plano_id, primeira, origem),
        }, timeout=15)
    pay = r.json()
    if r.status_code in (200, 201):
        try:
            _mp_aplicar(pay, user['id'])
        except Exception:
            logger.exception('Erro ao registrar pagamento PIX')
        dados = (pay.get('point_of_interaction') or {}).get('transaction_data') or {}
        return 200, {'ok': True, 'qr_code': dados.get('qr_code'), 'qr_code_base64': dados.get('qr_code_base64'),
                     'payment_id': pay.get('id'), 'valor': valor}
    return 400, {'error': pay.get('message', str(pay.get('cause', 'Erro')))}


def _mp_criar_preferencia(user, plano_id, voltar, origem=''):
    """Checkout do Mercado Pago (cartão, Pix ou saldo) com o preço do servidor
    → (http, corpo com init_point). `voltar` é a URL de volta sem a barra final."""
    import requests as http
    valor, primeira = _preco_para(user['id'], plano_id)
    _evento('checkout_started', user['id'], plano=plano_id, metodo='checkout_mp', origem=origem, valor=valor)
    pref = {
        'items': [{'title': MP_PLANOS[plano_id]['nome'] + (' (1º mês)' if primeira else ''),
                   'quantity': 1, 'unit_price': valor, 'currency_id': 'BRL'}],
        'payer': {'email': user['email']},
        'back_urls': {k: voltar.replace('{r}', v) for k, v in
                      (('success', 'sucesso'), ('failure', 'falha'), ('pending', 'pendente'))},
        'auto_return': 'approved',
        'notification_url': f'{_MP_BASE}/webhook/mercadopago',
        'external_reference': f"user_{user['id']}_{plano_id}",
        'metadata': _mp_metadata(user['id'], plano_id, primeira, origem),
    }
    r = http.post('https://api.mercadopago.com/checkout/preferences',
                  headers={'Authorization': f'Bearer {MP_ACCESS_TOKEN}', 'Content-Type': 'application/json'},
                  json=pref, timeout=15)
    resp = r.json()
    if r.status_code in (200, 201):
        return 200, {'ok': True, 'init_point': resp.get('init_point'),
                     'sandbox_init_point': resp.get('sandbox_init_point')}
    return 400, {'error': resp.get('message', 'Erro MP')}


def _usuario_por_id(uid):
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute('SELECT * FROM users WHERE id = %s AND ativo = TRUE', (uid,))
        row = c.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _url_pagar(uid, plano='starter', origem=''):
    url = f'{APP_URL}/pagar/{_oferta.token_pagar(app.secret_key, uid)}?plano={plano}'
    return url + (f'&origem={origem}' if origem else '')


def _amostra_leads(schema, limite=5):
    """Os leads com contato mais recentes da conta (só para o próprio dono,
    logado): nome, cidade e quais contatos existem, sem mostrar o contato."""
    if not re.match(r'^emp_\d+$', schema or ''):
        return []
    try:
        conn = _conn()
        try:
            c = conn.cursor()
            c.execute(f"""SELECT COALESCE(NULLIF(nome_fantasia, ''), razao_social) AS nome, cidade, estado,
                                 COALESCE(telefone, '') <> '' OR COALESCE(whatsapp, '') <> '' AS tem_tel,
                                 COALESCE(email, '') <> '' AS tem_email, COALESCE(cnpj, '') <> '' AS tem_cnpj
                          FROM {schema}.empresas
                          WHERE COALESCE(telefone, '') <> '' OR COALESCE(email, '') <> '' OR COALESCE(whatsapp, '') <> ''
                          ORDER BY encontrado_em DESC NULLS LAST LIMIT %s""", (limite,))
            return [dict(r) for r in c.fetchall() if r['nome']]
        finally:
            conn.close()
    except Exception:
        return []


def _origem_limpa(valor, padrao=''):
    """Origem do clique (cabecalho, aha, limite, vencido, email_2dias...):
    só [a-z0-9_], até 40 caracteres. Vai para paywall_viewed e checkout_started."""
    return re.sub(r'[^a-z0-9_]', '', str(valor or '').lower())[:40] or padrao


def _tela_pagar(user, plano_id, token, origem, expirado=False, amostra=None, rota=''):
    """Tela única de pagamento: link dos e-mails (sem login), teste vencido,
    cabeçalho do teste, momento aha, limite de 50 leads e renovação. Pix na
    hora e cartão pelo checkout do Mercado Pago."""
    if plano_id not in MP_PLANOS:
        plano_id = 'starter'
    schema = user.get('schema_name') or f"emp_{user['id']}"
    try:
        conn = _conn()
        try:
            resumo = emails_funil.resumo_leads(conn.cursor(), schema)
        finally:
            conn.close()
    except Exception:
        resumo = {'validos': 0, 'cnpj': 0, 'decisor': 0, 'contatados': 0}
    primeira = not _ja_pagou(user['id'])
    precos = {k: {'base': p['valor'], 'agora': _oferta.preco(p['valor'], primeira),
                  'base_txt': _oferta.reais(p['valor']), 'agora_txt': _oferta.reais(_oferta.preco(p['valor'], primeira))}
              for k, p in MP_PLANOS.items()}
    plano_atual = user.get('plano') or 'trial'
    expira = user.get('plano_expira')
    vigente = bool(expira and expira > _dt.datetime.now())
    props = {'origem': (origem or 'pagar')[:40], 'plano': plano_id}
    if rota:
        props['rota'] = rota[:40]
    _evento('paywall_viewed', user['id'], **props)
    return render_template('pagar.html', token=token, plano=plano_id, precos=precos, primeira=primeira,
                           resumo=resumo, expirado=expirado, amostra=amostra or [], origem=origem,
                           voltar_painel=(not expirado and session.get('user_id') == user['id']),
                           renovacao=plano_atual in MP_PLANOS, vigente=vigente,
                           cobranca_auto=user.get('mp_assinatura_status') == 'authorized',
                           garantia_dias=_oferta.GARANTIA_DIAS, marca_cnpj=os.environ.get('MARCA_CNPJ', ''),
                           ga_id=GA_MEASUREMENT_ID)


@app.route('/pagar/<token>')
@limiter.limit("30 per minute")
def pagar(token):
    """Link de pagamento em 1 clique (e-mails e tela de teste vencido).
    Link vencido (mais de 7 dias), do formato antigo ou adulterado: vai para
    /assinar com o mesmo plano e origem, que pede o login só se precisar."""
    uid = _oferta.uid_do_token(app.secret_key, token)
    user = _usuario_por_id(uid) if uid else None
    origem = _origem_limpa(request.args.get('origem'))
    if not user:
        plano = request.args.get('plano') if request.args.get('plano') in MP_PLANOS else 'starter'
        return redirect(f'/assinar?plano={plano}' + (f'&origem={origem}' if origem else ''))
    expira = user.get('plano_expira')
    expirado = (user.get('plano') or 'trial') == 'trial' and bool(expira and expira < _dt.datetime.now())
    resp = app.make_response(_tela_pagar(user, request.args.get('plano', 'starter'), token, origem, expirado))
    resp.headers['X-Robots-Tag'] = 'noindex, nofollow'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    return resp


def _uid_pagar_ou_404(token):
    uid = _oferta.uid_do_token(app.secret_key, token)
    user = _usuario_por_id(uid) if uid else None
    if not user:
        abort(404)
    return user


@app.route('/api/pagar/<token>/pix', methods=['POST'])
@limiter.limit("5 per minute")
def api_pagar_pix(token):
    if not MP_ACCESS_TOKEN:
        return jsonify({'error': 'Pagamento indisponível no momento'}), 503
    user = _uid_pagar_ou_404(token)
    d = request.get_json(silent=True) or {}
    plano_id = d.get('plano') if d.get('plano') in MP_PLANOS else 'starter'
    try:
        http_status, corpo = _mp_criar_pix(user, plano_id, _origem_limpa(d.get('origem'), 'pagar'))
    except Exception:
        logger.exception(request.path)
        return jsonify({'error': 'Erro ao gerar o Pix. Tente de novo em instantes.'}), 500
    return jsonify(corpo), http_status


@app.route('/api/pagar/<token>/cartao', methods=['POST'])
@limiter.limit("5 per minute")
def api_pagar_cartao(token):
    if not MP_ACCESS_TOKEN:
        return jsonify({'error': 'Pagamento indisponível no momento'}), 503
    user = _uid_pagar_ou_404(token)
    d = request.get_json(silent=True) or {}
    plano_id = d.get('plano') if d.get('plano') in MP_PLANOS else 'starter'
    try:
        http_status, corpo = _mp_criar_preferencia(
            user, plano_id, f'{_MP_BASE}/pagamento/{{r}}?t={token}', _origem_limpa(d.get('origem'), 'pagar'))
    except Exception:
        logger.exception(request.path)
        return jsonify({'error': 'Erro ao abrir o pagamento. Tente de novo em instantes.'}), 500
    return jsonify(corpo), http_status


@app.route('/api/pagar/<token>/status/<int:payment_id>')
@limiter.limit("30 per minute")
def api_pagar_status(token, payment_id):
    user = _uid_pagar_ou_404(token)
    if not MP_ACCESS_TOKEN:
        return jsonify({'status': 'indisponivel'}), 503
    pay = _mp_consultar(payment_id)
    if not pay:
        return jsonify({'status': 'desconhecido'}), 404
    status, plano = _mp_aplicar(pay, user['id'])
    return jsonify({'status': status, 'plano': plano})


def _mp_devolver(payment_id):
    """Devolução total no Mercado Pago → True se o MP aceitou."""
    import requests as http
    r = http.post(f'https://api.mercadopago.com/v1/payments/{int(payment_id)}/refunds',
                  headers={'Authorization': f'Bearer {MP_ACCESS_TOKEN}', 'Content-Type': 'application/json',
                           'X-Idempotency-Key': f'devolucao_{int(payment_id)}'},
                  json={}, timeout=20)
    return r.status_code in (200, 201)


def _garantia_da_conta(uid):
    """O pagamento coberto pela garantia (1ª compra, até 7 dias) ou None."""
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute("""SELECT mp_payment_id, status, aplicado_em, valor FROM pagamentos
                     WHERE user_id = %s AND aplicado_em IS NOT NULL ORDER BY aplicado_em""", (uid,))
        pags = [dict(r) for r in c.fetchall()]
    finally:
        conn.close()
    if not pags:
        return None
    return pags[0] if _oferta.pode_devolver(pags[0], _dt.datetime.now(), len(pags)) else None


@app.route('/api/garantia/devolver', methods=['POST'])
@limiter.limit("3 per hour")
@login_required
def api_garantia_devolver():
    """Garantia de 7 dias: devolve 100% da 1ª compra sem precisar falar com ninguém."""
    uid = session.get('user_id')
    pag = _garantia_da_conta(uid)
    if not pag:
        return jsonify({'error': f'A garantia vale para a 1ª compra, até {_oferta.GARANTIA_DIAS} dias depois.'}), 400
    user = get_current_user() or {}
    if user.get('mp_assinatura_id') and user.get('mp_assinatura_status') in ('authorized', 'pending', 'paused'):
        # devolução sem cancelar a assinatura deixaria a cobrança do mês seguinte
        if not MP_ACCESS_TOKEN or not _mp_assinatura_cancelar(user['mp_assinatura_id']):
            return jsonify({'error': 'O Mercado Pago não cancelou a cobrança automática agora. Tente de novo.'}), 502
        _evento('assinatura_cancelada', uid, por='devolucao')
        conn = _conn()
        try:
            c = conn.cursor()
            c.execute("UPDATE users SET mp_assinatura_status = 'cancelled' WHERE id = %s", (uid,))
            conn.commit()
        finally:
            conn.close()
    if not MP_ACCESS_TOKEN or not _mp_devolver(pag['mp_payment_id']):
        return jsonify({'error': 'O Mercado Pago não aceitou a devolução agora. Tente de novo em alguns minutos.'}), 502
    conn = _conn()
    try:
        c = conn.cursor()
        emails_funil.migrar(c)   # as colunas dos e-mails do teste podem ainda não existir num banco novo
        c.execute("UPDATE pagamentos SET status = 'refunded' WHERE mp_payment_id = %s", (pag['mp_payment_id'],))
        # Quem pediu a devolução não recebe depois "seu teste acabou" nem a
        # reativação (a reativação já pula quem teve pagamento liberado)
        c.execute("""UPDATE users SET plano = 'trial', plano_expira = NOW(), trial_email_expired_sent = TRUE,
                            trial_email_3d_sent = TRUE, trial_email_cota_sent = TRUE, trial_email_leads_sent = TRUE,
                            trial_email_contato_sent = TRUE, trial_email_semleads_sent = TRUE
                     WHERE id = %s""", (uid,))
        conn.commit()
    finally:
        conn.close()
    _evento('refund_requested', uid, valor=float(pag['valor'] or 0))
    return jsonify({'ok': True})


def _premiar_indicacoes():
    """Indique e ganhe: quem indicou ganha 30 dias quando o indicado paga e
    passa dos 7 dias da garantia (sem devolução). Uma vez por indicado."""
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS indicacao_premiada_em TIMESTAMP")
        conn.commit()
        c.execute("""SELECT u.id AS indicado, u.indicado_por AS quem FROM users u
                     JOIN users q ON q.id = u.indicado_por AND q.ativo AND q.id <> u.id
                     WHERE u.indicacao_premiada_em IS NULL
                       AND EXISTS (SELECT 1 FROM pagamentos p WHERE p.user_id = u.id AND p.status = 'approved'
                                   AND p.aplicado_em < NOW() - make_interval(days => %s))""",
                  (_oferta.GARANTIA_DIAS,))
        premios = [dict(r) for r in c.fetchall()]
        for p in premios:
            c.execute("UPDATE users SET indicacao_premiada_em = NOW() WHERE id = %s AND indicacao_premiada_em IS NULL "
                      "RETURNING id", (p['indicado'],))
            if not c.fetchone():
                continue
            c.execute("""UPDATE users SET plano = CASE WHEN plano IN ('starter', 'pro', 'enterprise') THEN plano
                                                       ELSE 'starter' END,
                                          plano_expira = GREATEST(COALESCE(plano_expira, NOW()), NOW())
                                                         + make_interval(days => %s)
                         WHERE id = %s""", (_oferta.PREMIO_INDICACAO_DIAS, p['quem']))
            conn.commit()
            _evento('referral_rewarded', p['quem'], indicado=p['indicado'], dias=_oferta.PREMIO_INDICACAO_DIAS)
        return len(premios)
    finally:
        conn.close()


@app.route('/api/pagamento/status/<int:payment_id>')
@login_required
def api_pagamento_status(payment_id):
    """A tela do Pix pergunta aqui; o servidor confirma com o Mercado Pago."""
    if not MP_ACCESS_TOKEN:
        return jsonify({'status': 'indisponivel'}), 503
    pay = _mp_consultar(payment_id)
    if not pay:
        return jsonify({'status': 'desconhecido'}), 404
    status, plano = _mp_aplicar(pay, session.get('user_id'))
    return jsonify({'status': status, 'plano': plano})


@app.route('/api/planos')
def api_planos():
    """Retorna planos disponíveis."""
    planos = []
    for key, p in MP_PLANOS.items():
        planos.append({
            'id': key, 'nome': p['nome'],
            'valor': p['valor'], 'descricao': p['descricao'],
        })
    return jsonify(planos)


@app.route('/api/checkout', methods=['POST'])
@login_required
def api_checkout():
    """Cria preferência de pagamento no Mercado Pago (preço com a oferta do 1º mês)."""
    if not MP_ACCESS_TOKEN:
        return jsonify({'error': 'Mercado Pago não configurado'}), 500
    data = request.get_json(silent=True) or {}
    plano_id = data.get('plano', 'starter')
    if plano_id not in MP_PLANOS:
        return jsonify({'error': 'Plano inválido'}), 400
    try:
        http_status, corpo = _mp_criar_preferencia(get_current_user(), plano_id,
                                                   f'{_MP_BASE}/pagamento/{{r}}',
                                                   _origem_limpa(data.get('origem'), 'painel'))
    except Exception:
        logger.exception(f'{request.path}')
        return jsonify({'error': 'Erro interno'}), 500
    return jsonify(corpo), http_status


@app.route('/webhook/mercadopago', methods=['POST'])
@limiter.limit("30 per minute")
def webhook_mercadopago():
    """Webhook do Mercado Pago. O aviso é só um gatilho: o pagamento é sempre
    lido no próprio MP com o nosso token (_mp_consultar) antes de liberar o
    plano, então um aviso forjado não libera nada. Com MP_WEBHOOK_SECRET
    configurado, a assinatura x-signature também é exigida."""
    mp_webhook_secret = os.environ.get('MP_WEBHOOK_SECRET', '')
    if mp_webhook_secret:
        x_sig = request.headers.get('x-signature', '')
        x_req_id = request.headers.get('x-request-id', '')
        # MP envia ts=xxx,v1=hash no x-signature
        sig_parts = dict(p.split('=', 1) for p in x_sig.split(',') if '=' in p)
        ts = sig_parts.get('ts', '')
        v1 = sig_parts.get('v1', '')
        data_id = request.args.get('data.id', request.args.get('id', ''))
        manifest = f'id:{data_id};request-id:{x_req_id};ts:{ts};'
        expected = _hmac.new(mp_webhook_secret.encode(), manifest.encode(),
                             'sha256').hexdigest()
        if not _igual(v1, expected):
            logger.warning('MP webhook assinatura invalida')
            return jsonify({'error': 'invalid signature'}), 401

    data = request.get_json(silent=True) or {}
    # Formato novo: {"type": "payment", "data": {"id": ...}}; antigo: ?topic=payment&id=...
    tipo = str(data.get('type') or request.args.get('topic') or request.args.get('type') or '')
    if data.get('type'):
        aviso_id = str((data.get('data') or {}).get('id') or '')
    else:
        aviso_id = str(request.args.get('data.id') or request.args.get('id') or '')
    if not MP_ACCESS_TOKEN:
        return jsonify({'ok': True})
    try:
        if tipo == 'payment' and aviso_id.isdigit():
            pay = _mp_consultar(aviso_id)
            if pay:
                _mp_aplicar(pay)
        elif tipo in ('subscription_preapproval', 'preapproval') and _cartao.id_valido(aviso_id):
            # teste com cartão: assinatura autorizada, pausada ou cancelada no MP
            pre = _mp_assinatura_http('GET', f'/preapproval/{aviso_id}')
            if pre:
                _mp_assinatura_sincronizar(pre)
        elif tipo in ('subscription_authorized_payment', 'authorized_payment') and aviso_id.isdigit():
            # cobrança mensal da assinatura: lê a cobrança e o pagamento no MP
            cobranca = _mp_assinatura_http('GET', f'/authorized_payments/{aviso_id}')
            pagamento_id = str(((cobranca or {}).get('payment') or {}).get('id') or '')
            if cobranca and pagamento_id.isdigit():
                pay = _mp_consultar(pagamento_id)
                if pay:
                    _mp_aplicar(pay, assinatura_id=str(cobranca.get('preapproval_id') or '') or None)
    except Exception:
        logger.exception("Erro no webhook Mercado Pago")
        return jsonify({'error': 'internal'}), 500

    return jsonify({'ok': True})


# -----------------------------------------------------------------------------
# Teste grátis com cartão (experimento teste_cartao; regras em assinatura_cartao.py)
# Desligado por padrão (EXP_TESTE_CARTAO_PCT=0). O cartão é digitado na página
# do Mercado Pago (init_point da assinatura), nunca aqui.
# -----------------------------------------------------------------------------

def _mp_assinatura_http(metodo, caminho, corpo=None):
    """Chamada à API de assinaturas do Mercado Pago → JSON ou None."""
    import requests as http
    cabecalhos = {'Authorization': f'Bearer {MP_ACCESS_TOKEN}', 'Content-Type': 'application/json'}
    if metodo == 'POST':
        cabecalhos['X-Idempotency-Key'] = f'assinatura_{secrets.token_hex(12)}'
    try:
        r = http.request(metodo, f'https://api.mercadopago.com{caminho}', headers=cabecalhos,
                         json=corpo, timeout=15)
    except Exception:
        logger.exception(f'MP assinatura {metodo} {caminho.split("/")[1]}')
        return None
    if r.status_code not in (200, 201):
        logger.warning(f'MP assinatura {metodo} {caminho.split("/")[1]}: HTTP {r.status_code}')
        return None
    try:
        return r.json()
    except ValueError:
        return None


def _mp_assinatura_sincronizar(pre, uid_esperado=None):
    """Grava na conta o estado da assinatura lida no MP. Só reconhece a
    assinatura que esta conta criou (mp_assinatura_id) e cuja referência é
    da própria conta. → status gravado ou None."""
    pid, status = str(pre.get('id') or ''), str(pre.get('status') or '')
    if not _cartao.id_valido(pid) or status not in _cartao.STATUS_CONHECIDOS:
        return None
    uid_ref, _ = _cartao.dono_da_referencia(pre.get('external_reference'))
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute('SELECT id, mp_assinatura_status, mp_assinatura_autorizada_em, mp_assinatura_valor '
                  'FROM users WHERE mp_assinatura_id = %s', (pid,))
        r = c.fetchone()
        if not r or r['id'] != uid_ref or (uid_esperado is not None and r['id'] != int(uid_esperado)):
            return None
        c.execute("""UPDATE users SET mp_assinatura_status = %s,
                            mp_assinatura_autorizada_em = CASE WHEN %s = 'authorized'
                                THEN COALESCE(mp_assinatura_autorizada_em, NOW()) ELSE mp_assinatura_autorizada_em END
                     WHERE id = %s""", (status, status, r['id']))
        conn.commit()
    finally:
        conn.close()
    if status == 'authorized' and not r['mp_assinatura_autorizada_em']:
        _evento('assinatura_autorizada', r['id'], plano=_cartao.PLANO,
                valor=float(r['mp_assinatura_valor'] or 0))
    elif status == 'cancelled' and r['mp_assinatura_status'] != 'cancelled':
        _evento('assinatura_cancelada', r['id'], por='mercadopago')
    return status


def _mp_assinatura_preco_cheio(uid, sid, plano):
    """Depois da 1ª cobrança pela metade, as próximas saem pelo preço cheio.
    Se o MP recusar, a próxima cobrança sai pela metade de novo (a favor do
    cliente) e o plano é liberado do mesmo jeito."""
    valor = MP_PLANOS[plano]['valor']
    if not _mp_assinatura_http('PUT', f'/preapproval/{sid}', {'auto_recurring': {'transaction_amount': valor}}):
        logger.warning(f'MP assinatura: preço cheio não gravado (user {uid})')
        return False
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute('UPDATE users SET mp_assinatura_valor = %s WHERE id = %s AND mp_assinatura_id = %s',
                  (valor, uid, sid))
        conn.commit()
    finally:
        conn.close()
    return True


def _pagina_do_mp(url):
    """init_point devolvido pelo MP: só segue se for página do Mercado Pago."""
    u = _urlparse(str(url or ''))
    return u.scheme == 'https' and (u.netloc == 'mercadopago.com.br' or u.netloc.endswith('.mercadopago.com.br')
                                   or u.netloc.endswith('.mercadopago.com'))


def _mp_assinatura_cancelar(sid):
    """Cancela a assinatura no MP (nenhuma cobrança nova) → True se aceitou."""
    return bool(_mp_assinatura_http('PUT', f'/preapproval/{sid}', {'status': 'cancelled'}))


def _texto_cartao(user):
    """Valores e data que a tela do cartão e o cadastro mostram (sempre do
    código: preço do plano e oferta do 1º mês)."""
    base = MP_PLANOS[_cartao.PLANO]['valor']
    primeira = True if not user else not _ja_pagou(user['id'])
    agora = _oferta.preco(base, primeira)
    data = None
    if user and user.get('plano_expira'):
        expira, _ = _utc_sem_fuso(user['plano_expira'])
        data = (expira - _dt.timedelta(hours=3)).strftime('%d/%m')
    return {'primeira': _oferta.reais(agora), 'depois': _oferta.reais(base), 'metade': primeira,
            'data': data, 'dias': TRIAL_DAYS, 'garantia': _oferta.GARANTIA_DIAS}


def _depois_do_cartao():
    """Cartão confirmado: segue o caminho normal do cadastro (painel com a
    primeira busca ou a configuração do robô)."""
    if session.get('just_registered') and not session.get('primeira_entrega'):
        return redirect(url_for('config_page'))
    return redirect(url_for('dashboard'))


@app.route('/teste/cartao')
@login_required
def teste_cartao():
    """Versão "com" do teste: cadastrar o cartão antes de abrir o painel."""
    user = get_current_user()
    if not user:
        return redirect(url_for('login'))
    if (user.get('teste_cartao') != _cartao.VERSOES[1] or (user.get('plano') or 'trial') != 'trial'
            or user.get('mp_assinatura_autorizada_em')):
        return redirect(url_for('dashboard'))
    if user.get('mp_assinatura_id') and MP_ACCESS_TOKEN:
        # voltou do Mercado Pago antes do aviso chegar: pergunta direto
        pre = _mp_assinatura_http('GET', f"/preapproval/{user['mp_assinatura_id']}")
        if pre and _mp_assinatura_sincronizar(pre, user['id']) == 'authorized':
            return _depois_do_cartao()
    _evento('paywall_viewed', user['id'], origem='teste_cartao', plano=_cartao.PLANO)
    return render_template('teste_cartao.html', user=user, cartao=_texto_cartao(user),
                           entrega=session.get('primeira_entrega'),
                           voltou=bool(request.args.get('voltou')), ga_id=GA_MEASUREMENT_ID)


@app.route('/teste/cartao/volta')
@login_required
def teste_cartao_volta():
    """back_url da assinatura: confere no MP e segue para o painel (ou de
    volta à tela do cartão, se ainda não foi autorizada)."""
    user = get_current_user()
    pid = request.args.get('preapproval_id') or (user or {}).get('mp_assinatura_id') or ''
    if user and MP_ACCESS_TOKEN and _cartao.id_valido(pid):
        pre = _mp_assinatura_http('GET', f'/preapproval/{pid}')
        if pre and _mp_assinatura_sincronizar(pre, user['id']) == 'authorized':
            return _depois_do_cartao()
    return redirect(url_for('teste_cartao', voltou=1))


@app.route('/api/teste/cartao', methods=['POST'])
@limiter.limit("5 per minute")
@login_required
def api_teste_cartao():
    """Cria a assinatura (1ª cobrança no fim do teste) e devolve a página do
    Mercado Pago onde a pessoa digita o cartão."""
    user = get_current_user()
    if (not user or user.get('teste_cartao') != _cartao.VERSOES[1]
            or (user.get('plano') or 'trial') != 'trial' or user.get('mp_assinatura_autorizada_em')):
        return jsonify({'error': 'Esta conta não está no teste com cartão.'}), 400
    if not MP_ACCESS_TOKEN:
        return jsonify({'error': 'Mercado Pago não configurado'}), 500
    uid = user['id']
    if user.get('mp_assinatura_id') and user.get('mp_assinatura_status') == 'pending':
        pre = _mp_assinatura_http('GET', f"/preapproval/{user['mp_assinatura_id']}")
        if pre and pre.get('status') == 'pending' and _pagina_do_mp(pre.get('init_point')):
            _evento('checkout_started', uid, plano=_cartao.PLANO, metodo='assinatura', origem='teste_cartao',
                    valor=float(user.get('mp_assinatura_valor') or 0))
            return jsonify({'ok': True, 'init_point': pre['init_point']})
    valor, _ = _preco_para(uid, _cartao.PLANO)
    expira, agora = _utc_sem_fuso(user.get('plano_expira'))
    inicio = _cartao.inicio_cobranca(expira, agora)
    corpo = _cartao.corpo_assinatura(uid, user['email'], _cartao.PLANO, MP_PLANOS[_cartao.PLANO]['nome'],
                                     valor, inicio, f'{_MP_BASE}/teste/cartao/volta')
    _evento('checkout_started', uid, plano=_cartao.PLANO, metodo='assinatura', origem='teste_cartao', valor=valor)
    pre = _mp_assinatura_http('POST', '/preapproval', corpo)
    if not pre or not _cartao.id_valido(pre.get('id')) or not _pagina_do_mp(pre.get('init_point')):
        return jsonify({'error': 'O Mercado Pago não abriu o cadastro do cartão agora. Tente de novo.'}), 502
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute("""UPDATE users SET mp_assinatura_id = %s, mp_assinatura_status = %s,
                            mp_assinatura_valor = %s, mp_assinatura_inicio = %s WHERE id = %s""",
                  (str(pre['id']), str(pre.get('status') or 'pending'), valor, inicio, uid))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'ok': True, 'init_point': pre['init_point']})


@app.route('/api/assinatura/cancelar', methods=['POST'])
@limiter.limit("5 per minute")
@login_required
def api_assinatura_cancelar():
    """Cancela a cobrança automática no cartão, sem falar com ninguém. No
    teste, o teste segue até o fim e nada é cobrado; no plano pago, ele vale
    até o fim do período já pago."""
    user = get_current_user()
    sid = (user or {}).get('mp_assinatura_id')
    if not sid or user.get('mp_assinatura_status') == 'cancelled':
        return jsonify({'error': 'Não há cobrança automática ativa nesta conta.'}), 400
    if not MP_ACCESS_TOKEN or not _mp_assinatura_cancelar(sid):
        return jsonify({'error': 'O Mercado Pago não confirmou o cancelamento agora. Tente de novo.'}), 502
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute("UPDATE users SET mp_assinatura_status = 'cancelled' WHERE id = %s", (user['id'],))
        conn.commit()
    finally:
        conn.close()
    _evento('assinatura_cancelada', user['id'], por='cliente',
            fase='teste' if (user.get('plano') or 'trial') == 'trial' else 'pago')
    return jsonify({'ok': True})


@app.route('/api/pagamento/pix', methods=['POST'])
@limiter.limit("5 per minute")
@login_required
def api_pagamento_pix():
    """Gera pagamento PIX via Mercado Pago (preço com a oferta do 1º mês)."""
    if not MP_ACCESS_TOKEN:
        return jsonify({'error': 'MP não configurado'}), 500
    data = request.get_json(silent=True) or {}
    plano_id = data.get('plano', 'starter')
    if plano_id not in MP_PLANOS:
        return jsonify({'error': 'Plano inválido'}), 400
    try:
        http_status, corpo = _mp_criar_pix(get_current_user(), plano_id,
                                           _origem_limpa(data.get('origem'), 'painel'))
    except Exception:
        logger.exception(f'{request.path}')
        return jsonify({'error': 'Erro interno'}), 500
    return jsonify(corpo), http_status


@app.route('/api/pagamento/cartao', methods=['POST'])
@limiter.limit("5 per minute")
@login_required
def api_pagamento_cartao():
    """Processa pagamento com cartão via MP — recebe token gerado no frontend pelo MercadoPago.js."""
    import requests as http
    if not MP_ACCESS_TOKEN:
        return jsonify({'error': 'MP não configurado'}), 500
    data = request.get_json(silent=True) or {}
    plano_id = data.get('plano', 'pro')
    plano = MP_PLANOS.get(plano_id)
    if not plano:
        return jsonify({'error': 'Plano inválido'}), 400
    user = get_current_user()
    valor, primeira = _preco_para(user['id'], plano_id)
    origem = _origem_limpa(data.get('origem'), 'painel')
    _evento('checkout_started', user['id'], plano=plano_id, metodo='cartao', origem=origem, valor=valor)
    card_token = data.get('token', '').strip()
    payment_method = data.get('payment_method_id', 'visa')
    cpf = data.get('cpf', '').replace('.', '').replace('-', '')
    installments = data.get('installments', 1)
    if not card_token:
        return jsonify({'error': 'Token do cartão é obrigatório. Use MercadoPago.js para tokenizar no navegador.'}), 400
    if not cpf:
        return jsonify({'error': 'CPF é obrigatório'}), 400
    try:
        r = http.post(
            'https://api.mercadopago.com/v1/payments',
            headers={
                'Authorization': f'Bearer {MP_ACCESS_TOKEN}',
                'Content-Type': 'application/json',
                # Chave única por tentativa: a fixa por cliente+plano fazia o MP
                # devolver a cobrança anterior (já vencida) na 2ª tentativa
                'X-Idempotency-Key': f"card_{user['id']}_{plano_id}_{secrets.token_hex(8)}",
            },
            json={
                'transaction_amount': valor,
                'token': card_token,
                'description': plano['nome'],
                'installments': installments,
                'payment_method_id': payment_method,
                'payer': {
                    'email': user['email'],
                    'identification': {
                        'type': 'CPF',
                        'number': cpf,
                    },
                },
                'metadata': _mp_metadata(user['id'], plano_id, primeira, origem),
            }, timeout=15)
        pay = r.json()
        status = pay.get('status')
        if pay.get('id'):
            try:
                _mp_aplicar(pay, user['id'])
            except Exception:
                logger.exception("Erro ao registrar pagamento cartao")
        if status == 'approved':
            return jsonify({'ok': True, 'status': 'approved'})
        elif status == 'in_process':
            return jsonify({
                'ok': True,
                'status': 'pending',
                'error': 'Pagamento em análise'})
        else:
            detail = pay.get('status_detail', '')
            msgs = {
                'cc_rejected_call_for_authorize':
                    'Cartão requer autorização. Ligue pro banco.',
                'cc_rejected_insufficient_amount':
                    'Saldo insuficiente.',
                'cc_rejected_bad_filled_security_code':
                    'CVV incorreto.',
                'cc_rejected_bad_filled_date':
                    'Data de validade incorreta.',
                'cc_rejected_bad_filled_other':
                    'Dados do cartão incorretos.',
            }
            return jsonify({
                'error': msgs.get(detail,
                    f'Pagamento recusado ({detail})')}), 400
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/pagamento/<resultado>')
def pagamento_resultado(resultado):
    """Volta do checkout do Mercado Pago: confere o pagamento no próprio MP
    (payment_id na URL) e só então diz que o plano está ativo. Quem pagou
    pelo link sem login volta com o token (?t=) do próprio link."""
    uid = session.get('user_id') or _oferta.uid_do_token(app.secret_key, request.args.get('t'))
    if not uid:
        session['login_next'] = '/dashboard'
        return redirect(url_for('login'))
    status, plano = '', None
    pid = request.args.get('payment_id') or request.args.get('collection_id') or ''
    if pid.isdigit() and MP_ACCESS_TOKEN:
        try:
            pay = _mp_consultar(pid)
            if pay:
                status, plano = _mp_aplicar(pay, uid)
        except Exception:
            logger.exception('MP: conferência na volta do checkout')
    nome = MP_PLANOS.get(plano or '', {}).get('nome', 'TurboVenda')
    if status == 'approved':
        titulo, desc, cor = 'Pagamento aprovado!', f'Seu plano {nome} está ativo.', '#22c55e'
    elif status in ('pending', 'in_process', 'authorized'):
        titulo, desc, cor = ('Pagamento em processamento',
                             'Assim que o Mercado Pago confirmar, o plano é ativado sozinho.', '#fbbf24')
    elif status in ('rejected', 'cancelled') or resultado == 'falha':
        titulo, desc, cor = ('Pagamento não aprovado',
                             'Tente novamente ou use outro método.', '#f87171')
    else:
        titulo, desc, cor = ('Recebemos seu retorno',
                             'O plano é ativado assim que o Mercado Pago confirmar o pagamento.', '#818cf8')
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8">
<title>Pagamento - TurboVenda</title>
<style>
body{{font-family:Inter,sans-serif;background:#060b18;
color:#f1f5f9;display:flex;align-items:center;
justify-content:center;min-height:100vh}}
.box{{text-align:center;background:#0d1526;
padding:40px;border-radius:16px;
border:1px solid rgba(255,255,255,.06)}}
h2{{color:{cor};margin-bottom:8px}}
a{{color:#818cf8;text-decoration:none}}
</style></head><body>
<div class="box">
<h2>{titulo}</h2><p>{desc}</p>
<br><a href="/dashboard">Ir para o Dashboard &rarr;</a>
</div></body></html>'''


AHA_CHAMADA_DIAS = 3


def _aha_recente(plano, ativo, total_leads, aha_em, agora=None):
    """Momento aha (1º lead com telefone ou e-mail): a chamada para assinar
    aparece logo depois dele, por 3 dias, só no teste em andamento. aha_em é
    gravado de hora em hora (_marcar_aha); até lá, lead na cota já é o aha."""
    if plano != 'trial' or not ativo or not total_leads:
        return False
    if aha_em is None:
        return True
    if aha_em.tzinfo is None:
        aha_em = aha_em.replace(tzinfo=_dt.timezone.utc)
    agora = agora or _dt.datetime.now(_dt.timezone.utc)
    return agora - aha_em <= _dt.timedelta(days=AHA_CHAMADA_DIAS)


@app.route('/api/meu-plano')
@login_required
def api_meu_plano():
    """Retorna info do plano do user logado."""
    user = get_current_user()
    plano = user.get('plano') or 'trial'
    expira = user.get('plano_expira')
    ativo = plano != 'trial'
    if expira:
        from datetime import datetime
        if isinstance(expira, str):
            expira = datetime.fromisoformat(expira)
        ativo = expira > datetime.now()
    # Info de limite de leads
    limite = PLAN_LEAD_LIMITS.get(plano)
    total_leads = 0
    try:
        schema = _get_schema()
        if schema:
            conn2 = _conn(schema)
            c2 = conn2.cursor()
            c2.execute(_sql_leads_na_cota(plano))
            total_leads = c2.fetchone()['total']
            conn2.close()
    except Exception:
        pass
    features = PLAN_FEATURES.get(plano, PLAN_FEATURES['trial'])
    garantia = None
    try:
        primeira = not _ja_pagou(user['id'])
        pag = None if primeira else _garantia_da_conta(user['id'])
        if pag:
            garantia = _oferta.garantia_ate(pag['aplicado_em']).strftime('%d/%m')
    except Exception:
        primeira = False
    precos = {k: _oferta.preco(p['valor'], primeira) for k, p in MP_PLANOS.items()}
    return jsonify({
        'aha_recente': _aha_recente(plano, ativo, total_leads, user.get('aha_em')),
        'precos': precos,
        'precos_txt': {k: _oferta.reais(v) for k, v in precos.items()},
        'oferta_1o_mes': primeira,
        'garantia_ate': garantia,
        'plano': plano,
        'ativo': ativo,
        'expira': str(expira) if expira else None,
        'limite_leads': limite,
        'total_leads': total_leads,
        'features': features,
        'trial_expirado': plano == 'trial' and not ativo,
        'cobranca_auto': user.get('mp_assinatura_status') == 'authorized',
        'indicacao': (f"{APP_URL}/?indica={_codigo_indicacao(session['user_id'])}"
                      if session.get('user_id') else None),
    })


# =============================================================================
# ADMIN PANEL
# =============================================================================

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_auth') and not _servico_ok():
            if request.path.startswith('/admin/api/'):
                return jsonify({'error': 'unauthorized'}), 401
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    return decorated


@app.route('/admin', methods=['GET', 'POST'])
@limiter.limit("5 per minute", methods=["POST"])
def admin_login():
    error = None
    if request.method == 'POST':
        # strip: a chave colada às vezes vem com espaço ou quebra de linha; em
        # bytes: compare_digest com str fora do ASCII dava erro 500 (30/11/2026)
        key = request.form.get('admin_key', '').strip()
        admin_key = os.environ.get('ADMIN_KEY', '').strip()
        if not admin_key:
            error = 'ADMIN_KEY não configurado no servidor'
        elif _igual(key, admin_key):
            session['admin_auth'] = True
            return redirect(url_for('admin_dashboard'))
        else:
            error = 'Senha incorreta'
    if session.get('admin_auth'):
        return redirect(url_for('admin_dashboard'))
    return render_template('admin.html', error=error)


@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    return render_template('admin.html',
                           worker_receita=_status_worker_receita())


@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_auth', None)
    return redirect(url_for('admin_login'))


# =============================================================================
# Medição de tráfego no próprio banco (padrão do portfólio): pageviews das
# páginas públicas e cliques de CTA. Sem IP e sem user-agent gravados (LGPD);
# complementa o GA4, que só carrega com consentimento e some com ad-block.
# =============================================================================

_TRAF_FORA = ('/api/', '/admin', '/dashboard', '/configurar', '/static/', '/t/',
              '/webhook/', '/oauth/', '/pagamento/', '/agendar/',
              '/trial-expirado', '/logout', '/health')
_BOT_UA = ('bot', 'crawl', 'spider', 'slurp', 'bing', 'google', 'yandex', 'baidu',
           'duckduck', 'facebookexternalhit', 'whatsapp', 'telegram', 'ahrefs',
           'semrush', 'headless', 'python', 'curl', 'wget', 'go-http', 'okhttp',
           'axios', 'java/', 'lighthouse', 'preview', 'monitor', 'uptime',
           'scrapy', 'httpclient', 'node-fetch')
# Monitor de crawlers (Fase 3 do growth): nome normalizado do robô a partir
# do user-agent. Os de IA (OpenAI, Anthropic, Perplexity) ficam como declarados;
# Googlebot, Bingbot e Applebot são confirmados pelo DNS reverso do limitador.
_ROBOS = (
    ('oai-searchbot', 'OAI-SearchBot'), ('chatgpt-user', 'ChatGPT-User'), ('gptbot', 'GPTBot'),
    ('claude-searchbot', 'Claude-SearchBot'), ('claude-user', 'Claude-User'),
    ('claudebot', 'ClaudeBot'), ('anthropic-ai', 'anthropic-ai'),
    ('perplexity-user', 'Perplexity-User'), ('perplexitybot', 'PerplexityBot'),
    ('google-inspectiontool', 'Google-InspectionTool'), ('googleother', 'GoogleOther'),
    ('googlebot', 'Googlebot'), ('bingbot', 'Bingbot'), ('adidxbot', 'Bingbot'),
    ('applebot-extended', 'Applebot-Extended'), ('applebot', 'Applebot'),
    ('duckduckbot', 'DuckDuckBot'), ('yandexbot', 'YandexBot'), ('meta-externalagent', 'Meta-ExternalAgent'),
    ('ccbot', 'CCBot'), ('bytespider', 'Bytespider'), ('amazonbot', 'Amazonbot'),
    ('mistralai-user', 'MistralAI-User'), ('youbot', 'YouBot'),
    ('ahrefsbot', 'AhrefsBot'), ('semrushbot', 'SemrushBot'),
)
_ROBOS_DNS = {'Googlebot', 'Google-InspectionTool', 'Bingbot', 'Applebot'}


def _nome_do_robo(ua):
    ua = (ua or '').lower()
    return next((nome for chave, nome in _ROBOS if chave in ua), '')


_TRAF_SQL = """
CREATE TABLE IF NOT EXISTS pageviews (
    id           BIGSERIAL PRIMARY KEY,
    path         TEXT NOT NULL,
    referrer     TEXT DEFAULT '',
    utm_source   TEXT DEFAULT '',
    utm_medium   TEXT DEFAULT '',
    utm_campaign TEXT DEFAULT '',
    is_bot       BOOLEAN DEFAULT false,
    created_at   TIMESTAMPTZ DEFAULT now()
);
ALTER TABLE pageviews ADD COLUMN IF NOT EXISTS entrada BOOLEAN DEFAULT false;
ALTER TABLE pageviews ADD COLUMN IF NOT EXISTS robo TEXT DEFAULT '';
ALTER TABLE pageviews ADD COLUMN IF NOT EXISTS robo_verificado BOOLEAN DEFAULT false;
ALTER TABLE pageviews ADD COLUMN IF NOT EXISTS status SMALLINT;
CREATE INDEX IF NOT EXISTS idx_pageviews_created ON pageviews(created_at);
CREATE TABLE IF NOT EXISTS cta_cliques (
    id           BIGSERIAL PRIMARY KEY,
    path         TEXT NOT NULL,
    cta          TEXT DEFAULT '',
    destino      TEXT DEFAULT '',
    utm_source   TEXT DEFAULT '',
    utm_medium   TEXT DEFAULT '',
    utm_campaign TEXT DEFAULT '',
    created_at   TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_cta_cliques_created ON cta_cliques(created_at);
CREATE TABLE IF NOT EXISTS eventos (
    id         BIGSERIAL PRIMARY KEY,
    nome       TEXT NOT NULL,
    user_id    BIGINT,
    props      JSONB DEFAULT '{}',
    criado_em  TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_eventos_nome ON eventos(nome, criado_em);
CREATE INDEX IF NOT EXISTS idx_eventos_user ON eventos(user_id);
ALTER TABLE users ADD COLUMN IF NOT EXISTS first_touch JSONB;
ALTER TABLE users ADD COLUMN IF NOT EXISTS last_touch JSONB;
ALTER TABLE users ADD COLUMN IF NOT EXISTS aha_em TIMESTAMPTZ;
"""

# Eventos do funil (objeto_ação), gravados no servidor; ver growth/eventos.md.
# Os que o navegador pode mandar (/api/t/evento) são só os desta lista.
EVENTOS_DO_NAVEGADOR = {'paywall_viewed'}


def _evento(nome, user_id=None, **props):
    """Best-effort, pela mesma fila da telemetria: nunca atrasa a resposta."""
    _traf_enfileirar('ev', (nome, user_id, psycopg2.extras.Json(props)))


# Atribuição: primeiro e último toque externo, em cookies próprios, sem dado
# pessoal (página de entrada, domínio de origem e utm). Não grava se o
# visitante recusou cookies no banner (tv_consent=rejected) e apaga o que havia.
_TOQUE_DIAS = 90


def _toque_atual(ref):
    a = request.args
    toque = {'lp': request.path[:120], 'ref': _urlparse(ref).netloc.lower()[:60] if ref else '',
             'us': a.get('utm_source', '')[:40], 'um': a.get('utm_medium', '')[:40],
             'uc': a.get('utm_campaign', '')[:80], 't': int(time.time())}
    if a.get('indica'):
        toque['in'] = a.get('indica', '')[:40]   # link de indicação de um cliente
    return toque


# Indicação (Fase 7): cada conta tem um link /?indica=<código>; o cadastro que
# chega por ele grava users.indicado_por. Prêmio: 30 dias para quem indicou quando
# o indicado paga e passa da garantia (_premiar_indicacoes, oferta.py).
def _codigo_indicacao(uid):
    assinatura = _hmac.new(str(app.secret_key).encode(), f'indica:{int(uid)}'.encode(),
                           'sha256').hexdigest()[:8]
    return f'{int(uid)}-{assinatura}'


def _quem_indicou(codigo):
    uid = (codigo or '').split('-', 1)[0]
    if uid.isascii() and uid.isdigit() and _igual(_codigo_indicacao(int(uid)), codigo):
        return int(uid)
    return None


# Experimentos A/B próprios (Fase 6; plano em growth/experimentos.md): uma
# variável por teste, divisão estável por visitante (cookie tv_vid), exposição
# gravada só para visita de pessoa (sem robô nem pré-carregamento) e clique
# pelo data-cta com o sufixo da versão. Quem recusou cookies vê a 1ª versão.
# O pseo_cta (botão do topo das páginas segmento × cidade, 30/11 a 08/12/2026)
# acabou quando a página foi reescrita para quem vende (ação tv-paginas-vendedor).
EXPERIMENTOS = {
    # teste grátis sem cartão (hoje) x com cartão (ação tv-ab-cartao)
    'teste_cartao': _cartao.VERSOES,
}


def _alocacao_teste_cartao():
    """% dos visitantes na versão "com": EXP_TESTE_CARTAO_PCT, padrão 0
    (desligado). Sem Mercado Pago configurado, sempre desligado."""
    return _cartao.pct(os.environ.get(_cartao.VARIAVEL_PCT)) if MP_ACCESS_TOKEN else 0


# Experimentos com alocação configurável: % na última versão (o resto fica na
# 1ª). 0 = desligado: ninguém é sorteado, nada é exposto nem atribuído.
# Sem entrada aqui, divisão igual entre as versões.
_EXP_ALOCACAO = {'teste_cartao': _alocacao_teste_cartao}


def experimento_ligado(exp):
    if exp not in EXPERIMENTOS:
        return False
    alocacao = _EXP_ALOCACAO.get(exp)
    return alocacao is None or alocacao() > 0


def _visitante():
    vid = request.cookies.get('tv_vid') or getattr(g, 'tv_vid_novo', None)
    if not vid:
        vid = g.tv_vid_novo = secrets.token_hex(8)
    return vid


def variante(exp, registrar=True):
    """Versão do visitante neste experimento. registrar=False só consulta
    (ex.: no cadastro, para atribuir a conversão sem contar exposição)."""
    versoes = EXPERIMENTOS.get(exp)
    if not versoes or not experimento_ligado(exp):
        return None
    if request.cookies.get('tv_consent') == 'rejected':
        v = versoes[0]
    elif not registrar and not request.cookies.get('tv_vid'):
        return None
    else:
        balde = int(hashlib.sha256(f'{exp}:{_visitante()}'.encode()).hexdigest(), 16)
        alocacao = _EXP_ALOCACAO.get(exp)
        if alocacao:
            v = versoes[-1] if balde % 100 < alocacao() else versoes[0]
        else:
            v = versoes[balde % len(versoes)]
    if registrar:
        if not hasattr(g, 'experimentos'):
            g.experimentos = {}
        g.experimentos[exp] = v
    return v


app.jinja_env.globals['variante'] = variante


def _toques_do_visitante():
    """(first_touch, last_touch) dos cookies, ou None."""
    def ler(nome):
        try:
            v = json.loads(request.cookies.get(nome) or 'null')
            return v if isinstance(v, dict) else None
        except ValueError:
            return None
    return ler('tv_ft'), ler('tv_lt')
# Guarda a UTM da chegada e avisa o servidor a cada clique em CTA (link para
# /cadastro ou elemento com data-cta); sendBeacon não atrasa a navegação
# Página pré-carregada pelo navegador (o Chrome busca os primeiros resultados
# do Google antes do clique, via proxy, com "Sec-Purpose: prefetch"): o
# servidor não sabe se a pessoa vai abrir. Ela fica marcada como
# "precarregamento" e a visita só conta quando a página é aberta de fato,
# pelo aviso abaixo. Antes disso a telemetria contava ~2,4x os cliques do GSC.
_TRAF_PRE_SCRIPT = (
    "<script>(function(){function f(){try{var q=new URLSearchParams(location.search);"
    "navigator.sendBeacon('/api/t/pv',new Blob([JSON.stringify({path:location.pathname,"
    "ref:document.referrer,utm_source:q.get('utm_source')||'',utm_medium:q.get('utm_medium')"
    "||'',utm_campaign:q.get('utm_campaign')||''})],{type:'application/json'}))}catch(e){}}"
    "if(!navigator.sendBeacon)return;if(document.prerendering){document.addEventListener("
    "'prerenderingchange',f,{once:true})}else{f()}})();</script>")


def _e_precarregamento():
    proposito = (request.headers.get('Sec-Purpose', '') + ' '
                 + request.headers.get('Purpose', '')).lower()
    return 'prefetch' in proposito or 'prerender' in proposito


_TRAF_SCRIPT = (
    "<script>(function(){var L=window.localStorage;function g(k){try{return L.getItem(k)||''}"
    "catch(e){return ''}}try{var q=new URLSearchParams(location.search);['utm_source',"
    "'utm_medium','utm_campaign'].forEach(function(k){var v=q.get(k);if(v)L.setItem(k,v)})}"
    "catch(e){}document.addEventListener('click',function(e){var a=e.target.closest&&"
    "e.target.closest('a[href*=\"/cadastro\"],[data-cta]');if(!a||!navigator.sendBeacon)return;"
    "var d={path:location.pathname,cta:a.getAttribute('data-cta')||(a.textContent||'')"
    ".trim().slice(0,60),destino:a.getAttribute('href')||'',utm_source:g('utm_source'),"
    "utm_medium:g('utm_medium'),utm_campaign:g('utm_campaign')};try{navigator.sendBeacon("
    "'/api/t/cta',new Blob([JSON.stringify(d)],{type:'application/json'}))}catch(x){}},true)"
    "})();</script>")

_traf_fila = None
_traf_lock = threading.Lock()


def _traf_gravador(fila):
    """Thread única que grava em lote a cada ~2 s."""
    import queue as _queue
    tabelas_ok = False
    while True:
        itens = [fila.get()]
        time.sleep(2)
        while True:
            try:
                itens.append(fila.get_nowait())
            except _queue.Empty:
                break
        try:
            conn = _conn()
            try:
                c = conn.cursor()
                if not tabelas_ok:
                    c.execute(_TRAF_SQL)
                    tabelas_ok = True
                pvs = [v for t, v in itens if t == 'pv']
                ctas = [v for t, v in itens if t == 'cta']
                evs = [v for t, v in itens if t == 'ev']
                if evs:
                    psycopg2.extras.execute_values(
                        c, "INSERT INTO eventos (nome, user_id, props) VALUES %s", evs)
                if pvs:
                    psycopg2.extras.execute_values(
                        c, "INSERT INTO pageviews (path, referrer, utm_source, "
                           "utm_medium, utm_campaign, is_bot, entrada, robo, "
                           "robo_verificado, status) VALUES %s", pvs)
                if ctas:
                    psycopg2.extras.execute_values(
                        c, "INSERT INTO cta_cliques (path, cta, destino, utm_source, "
                           "utm_medium, utm_campaign) VALUES %s", ctas)
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.debug(f'trafego: gravação falhou (ignorada): {e}')


def _traf_enfileirar(tipo, valores):
    """Best-effort: nunca atrasa nem derruba a resposta."""
    global _traf_fila
    if not DATABASE_URL:
        return
    if _traf_fila is None:
        import queue as _queue
        with _traf_lock:
            if _traf_fila is None:
                fila = _queue.Queue(maxsize=5000)
                threading.Thread(target=_traf_gravador, args=(fila,),
                                 daemon=True).start()
                _traf_fila = fila
    try:
        _traf_fila.put_nowait((tipo, valores))
    except Exception:
        pass


@app.after_request
def _trafego_pageview(resp):
    try:
        if request.method not in ('GET', 'HEAD') or request.path.startswith(_TRAF_FORA):
            return resp
        ua = (request.headers.get('User-Agent') or '').lower()
        robo = _nome_do_robo(ua)
        pagina_html = (request.method == 'GET' and resp.status_code == 200
                       and not resp.direct_passthrough
                       and 'text/html' in (resp.content_type or ''))
        # Robô conhecido entra sempre (llms.txt, robots.txt, sitemap, 404,
        # 429); visita comum só quando é página HTML servida com sucesso
        if not robo and not pagina_html:
            return resp
        ref = (request.headers.get('Referer') or '')[:300]
        interno = _urlparse(ref).netloc.lower().endswith('turbovenda.com.br')
        a = request.args
        verificado = robo in _ROBOS_DNS and _buscador_verificado()
        if not verificado and robo in _robos_ia.FAIXAS:   # OpenAI e Perplexity: IP na faixa oficial
            verificado = bool(_robos_ia.verificado(robo, request.remote_addr))
        pre = not robo and _e_precarregamento()
        _traf_enfileirar('pv', (
            request.path[:300], '' if interno else ref,
            a.get('utm_source', '')[:120], a.get('utm_medium', '')[:120],
            a.get('utm_campaign', '')[:120],
            pre or bool(robo) or not ua or any(b in ua for b in _BOT_UA),
            not interno and not pre,
            'precarregamento' if pre else robo, verificado, resp.status_code))
        if not pagina_html:
            return resp
        if not robo and not pre:
            if request.cookies.get('tv_consent') == 'rejected':
                for nome in ('tv_ft', 'tv_lt'):
                    if nome in request.cookies:
                        resp.delete_cookie(nome)
            else:
                externo = (not interno and ref) or a.get('utm_source') or a.get('indica')
                if externo or 'tv_ft' not in request.cookies:
                    toque = json.dumps(_toque_atual('' if interno else ref), separators=(',', ':'))
                    opcoes = dict(max_age=_TOQUE_DIAS * 86400, secure=request.is_secure,
                                  httponly=True, samesite='Lax')
                    if 'tv_ft' not in request.cookies:
                        resp.set_cookie('tv_ft', toque, **opcoes)
                    if externo:
                        resp.set_cookie('tv_lt', toque, **opcoes)
                if getattr(g, 'tv_vid_novo', None):
                    resp.set_cookie('tv_vid', g.tv_vid_novo, max_age=365 * 86400,
                                    secure=request.is_secure, httponly=True, samesite='Lax')
            # A exposição do A/B é contada no navegador (/api/t/evento, js=1):
            # aqui, até robô com User-Agent de Chrome entrava (regra 12 do v2).
        html = resp.get_data(as_text=True)
        if '</body>' in html and '/api/t/cta' not in html:
            extra = (_TRAF_PRE_SCRIPT if pre else '') + _TRAF_SCRIPT
            resp.set_data(html.replace('</body>', extra + '</body>', 1))
    except Exception:
        pass
    return resp


@app.route('/api/t/cta', methods=['POST'])
@limiter.limit("60 per minute", key_func=_ip_cliente)
def api_trafego_cta():
    d = request.get_json(silent=True, force=True) or {}

    def g(k, n):
        return str(d.get(k) or '')[:n]
    if g('path', 300).startswith('/'):
        _traf_enfileirar('cta', (g('path', 300), g('cta', 80), g('destino', 300),
                                 g('utm_source', 120), g('utm_medium', 120),
                                 g('utm_campaign', 120)))
    return ('', 204)


@app.route('/api/csp-report', methods=['POST'])
@limiter.limit("30 per minute", key_func=_ip_cliente)
def api_csp_report():
    """Violações da CSP em Report-Only: só host bloqueado, diretiva e página."""
    d = (request.get_json(silent=True, force=True) or {}).get('csp-report') or {}
    bloqueado = str(d.get('blocked-uri') or '')
    _evento('csp_violation', None,
            diretiva=str(d.get('effective-directive') or d.get('violated-directive') or '')[:60],
            bloqueado=(_urlparse(bloqueado).netloc or bloqueado)[:80],
            pagina=_urlparse(str(d.get('document-uri') or '')).path[:120])
    return ('', 204)


@app.route('/api/t/evento', methods=['POST'])
@limiter.limit("30 per minute", key_func=_ip_cliente)
def api_trafego_evento():
    """Eventos que só o navegador vê (ex.: paywall_viewed); lista fechada."""
    d = request.get_json(silent=True, force=True) or {}
    nome = str(d.get('nome') or '')
    ua = (request.headers.get('User-Agent') or '').lower()
    if not ua or _nome_do_robo(ua) or any(b in ua for b in _BOT_UA):
        return ('', 204)   # robô e crawler ficam fora de qualquer taxa do funil
    if nome in EVENTOS_DO_NAVEGADOR:
        _evento(nome, session.get('user_id'), origem=str(d.get('origem') or '')[:40],
                plano=str(d.get('plano') or '')[:20])
    elif nome == 'experimento_exposto':
        # exposição do A/B contada no navegador (página rodou de verdade):
        # no servidor, robô com cara de Chrome ainda era ~93% das exposições
        p = d.get('props') if isinstance(d.get('props'), dict) else {}
        exp, v = str(p.get('exp') or ''), str(p.get('variante') or '')
        if v in EXPERIMENTOS.get(exp, ()) and experimento_ligado(exp):
            _evento('experimento_exposto', session.get('user_id'), exp=exp, variante=v,
                    path=str(d.get('path') or '')[:120], js=1)
    elif nome in _crescimento.EVENTOS_NAVEGADOR_CRESCIMENTO and _props_evento_crescimento:
        props = _props_evento_crescimento(d.get('props'))
        caminho = str(d.get('path') or '')
        if caminho.startswith('/') and len(caminho) <= 200:
            props['path'] = caminho
        _evento(nome, session.get('user_id'), **props)
    return ('', 204)


def _marcar_aha():
    """Momento aha = 1º lead com telefone ou e-mail no painel. Marca users.aha_em
    e grava aha_reached com as horas desde o cadastro (contas dos últimos 30 dias)."""
    marcados = 0
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute("""SELECT id, schema_name, criado_em FROM users WHERE aha_em IS NULL
                     AND schema_name ~ '^emp_[0-9]+$' AND criado_em > NOW() - INTERVAL '30 days'""")
        for u in c.fetchall():
            try:
                c.execute(f"""SELECT MIN(encontrado_em) AS em FROM {u['schema_name']}.empresas
                              WHERE COALESCE(telefone, '') <> '' OR COALESCE(email, '') <> ''""")
                em = c.fetchone()['em']
            except Exception:
                conn.rollback()
                continue
            if em:
                c.execute('UPDATE users SET aha_em = %s WHERE id = %s', (em, u['id']))
                conn.commit()
                try:
                    horas = max(0.0, (em - u['criado_em']).total_seconds() / 3600)
                except Exception:   # um com fuso e outro sem, ou criado_em vazio
                    horas = None
                _evento('aha_reached', u['id'], horas_ate_aha=round(horas, 1) if horas is not None else None)
                marcados += 1
    finally:
        conn.close()
    return marcados


@app.route('/api/t/pv', methods=['POST'])
@limiter.limit("60 per minute", key_func=_ip_cliente)
def api_trafego_pv():
    """Visita de verdade a uma página que o navegador tinha pré-carregado
    (ver _TRAF_PRE_SCRIPT): só aqui ela conta como entrada."""
    d = request.get_json(silent=True, force=True) or {}

    def g(k, n):
        return str(d.get(k) or '')[:n]
    path, ref = g('path', 300), g('ref', 300)
    ua = (request.headers.get('User-Agent') or '').lower()
    if (path.startswith('/') and not path.startswith(_TRAF_FORA)
            and ua and not _nome_do_robo(ua) and not any(b in ua for b in _BOT_UA)):
        interno = _urlparse(ref).netloc.lower().endswith('turbovenda.com.br')
        _traf_enfileirar('pv', (path, '' if interno else ref, g('utm_source', 120),
                                g('utm_medium', 120), g('utm_campaign', 120),
                                False, not interno, '', False, 200))
    return ('', 204)


@app.route('/admin/trafego')
@admin_required
def admin_trafego():
    """Visitas humanas (bots fora) por dia, página e origem, e cliques de CTA."""
    dias = max(1, min(request.args.get('dias', 30, type=int) or 30, 365))
    janela = "created_at > now() - (%s * interval '1 day')"
    humano = "is_bot = false"
    dia_br = "DATE(created_at AT TIME ZONE 'America/Sao_Paulo')"
    origem = ("COALESCE(NULLIF(utm_source, ''), NULLIF(split_part(regexp_replace("
              "referrer, '^https?://(www\\.)?', ''), '/', 1), ''), 'direto')")
    dados, erro = {}, None
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute(_TRAF_SQL)
        conn.commit()

        def q(sql, *extra):
            c.execute(sql, (dias,) + extra)
            return c.fetchall()
        dados['totais'] = q(
            f"SELECT COUNT(*) FILTER (WHERE {humano}) AS visitas, "
            f"COUNT(*) FILTER (WHERE {humano} AND entrada) AS entradas, "
            f"COUNT(*) FILTER (WHERE is_bot) AS bots FROM pageviews WHERE {janela}")[0]
        dados['cliques'] = q(f"SELECT COUNT(*) AS n FROM cta_cliques WHERE {janela}")[0]['n']
        dados['por_dia'] = q(
            f"SELECT {dia_br} AS dia, COUNT(*) AS visitas, "
            f"COUNT(*) FILTER (WHERE entrada) AS entradas FROM pageviews "
            f"WHERE {janela} AND {humano} GROUP BY 1 ORDER BY 1 DESC")
        cl_dia = {r['dia']: r['n'] for r in q(
            f"SELECT {dia_br} AS dia, COUNT(*) AS n FROM cta_cliques "
            f"WHERE {janela} GROUP BY 1")}
        for r in dados['por_dia']:
            r['cliques'] = cl_dia.get(r['dia'], 0)
        dados['paginas'] = q(
            f"SELECT path, COUNT(*) AS visitas, COUNT(*) FILTER (WHERE entrada) "
            f"AS entradas FROM pageviews WHERE {janela} AND {humano} "
            f"GROUP BY path ORDER BY visitas DESC LIMIT 40")
        dados['origens'] = q(
            f"SELECT {origem} AS origem, COUNT(*) AS entradas FROM pageviews "
            f"WHERE {janela} AND {humano} AND entrada GROUP BY 1 "
            f"ORDER BY entradas DESC LIMIT 30")
        dados['campanhas'] = q(
            f"SELECT utm_campaign, utm_source, utm_medium, COUNT(*) AS entradas "
            f"FROM pageviews WHERE {janela} AND {humano} AND entrada "
            f"AND utm_campaign <> '' GROUP BY 1, 2, 3 ORDER BY entradas DESC LIMIT 30")
        dados['ctas'] = q(
            f"SELECT path, cta, COUNT(*) AS n FROM cta_cliques WHERE {janela} "
            f"GROUP BY 1, 2 ORDER BY n DESC LIMIT 30")
        dados['robos'] = q(
            f"SELECT robo, COUNT(*) AS acessos, COUNT(DISTINCT path) AS paginas, "
            f"COUNT(*) FILTER (WHERE robo_verificado) AS verificados, "
            f"COUNT(*) FILTER (WHERE status = 429) AS bloqueados, "
            f"COUNT(*) FILTER (WHERE path IN ('/llms.txt', '/llms-full.txt')) AS llms, "
            f"MAX(created_at) AS ultimo FROM pageviews "
            f"WHERE {janela} AND robo <> '' GROUP BY robo ORDER BY acessos DESC")
    except Exception as e:
        logger.exception('admin_trafego')
        erro = str(e)
    finally:
        if conn:
            conn.close()
    return render_template('admin_trafego.html', dias=dias, d=dados, erro=erro)


# =============================================================================
# Medição orgânica (Fase 6 do growth): ingestão diária de Search Console e
# Bing (só com credenciais), relatório semanal e painel /admin/organico
# =============================================================================

import medicao  # noqa: E402

_MEDICAO_TRAVA = 7700502


def _medicao_passada(agora_br):
    """Ingestão às 6h e relatório semanal às segundas, 8h (horário de Brasília)."""
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute('SELECT pg_try_advisory_lock(%s) AS ok', (_MEDICAO_TRAVA,))
        if not c.fetchone()['ok']:
            return
        try:
            medicao.criar_tabelas(c)
            conn.commit()
            if agora_br.hour == 6:
                cred, prop = os.environ.get('GSC_CREDENCIAIS_JSON'), os.environ.get('GSC_PROPRIEDADE')
                if cred and prop:
                    logger.info(f'medicao: GSC {medicao.ingerir_gsc(conn, cred, prop)} linhas')
                if os.environ.get('BING_API_KEY'):
                    logger.info(f"medicao: Bing {medicao.ingerir_bing(conn, os.environ['BING_API_KEY'])} linhas")
            if agora_br.weekday() == 0 and agora_br.hour == 8:
                semana, _ = medicao.salvar_relatorio_semanal(conn, agora_br.date())
                logger.info(f'medicao: relatório semanal de {semana} gerado')
            conn.rollback()
            try:
                _marcar_aha()
            except Exception:
                logger.exception('medicao: marcação do aha falhou')
            if (agora_br.hour == 7 and os.environ.get('ANTHROPIC_API_KEY')
                    and _sov_pendente(c, agora_br.date())):
                conn.rollback()
                _rodar_share_of_voice()
        finally:
            conn.rollback()
            c.execute('SELECT pg_advisory_unlock(%s)', (_MEDICAO_TRAVA,))
            conn.commit()
    finally:
        conn.close()


def _sov_pendente(c, hoje):
    """Medição de citação em IA: uma rodada por mês (decisão de 09/11/2026,
    ~US$ 4 por rodada). Pendente se não houve rodada neste mês."""
    c.execute("SELECT to_regclass('share_of_voice') AS t")
    if not c.fetchone()['t']:
        return True
    c.execute('SELECT MAX(rodada) AS r FROM share_of_voice')
    ultima = c.fetchone()['r']
    return not ultima or ultima < hoje.replace(day=1)


def _rodar_share_of_voice():
    """As 30 perguntas fixas do ICP ao Claude com busca na web; grava em
    share_of_voice (aparece no /admin/organico)."""
    import subprocess
    raiz = os.path.dirname(os.path.abspath(__file__))
    r = subprocess.run([sys.executable, os.path.join('growth', 'ferramentas', 'share_of_voice.py')],
                       cwd=raiz, capture_output=True, text=True, timeout=3600)
    fim = (r.stdout or '').strip().splitlines()[-1:] or [(r.stderr or '')[-300:]]
    logger.info(f'medicao: share of voice mensal (código {r.returncode}): {fim[0]}')


def _medicao_loop():
    time.sleep(300)
    while True:
        try:
            _medicao_passada(_dt.datetime.utcnow() - _dt.timedelta(hours=3))
        except Exception:
            logger.exception('medicao: falha na passada')
        # acorda perto da virada da hora seguinte
        time.sleep(3600 - time.time() % 3600 + 60)


if DATABASE_URL and os.environ.get('RAILWAY_ENVIRONMENT_ID'):
    threading.Thread(target=_medicao_loop, daemon=True).start()


@app.route('/admin/organico')
@admin_required
def admin_organico():
    dados, relatorio, erro = {}, None, None
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute(_TRAF_SQL)
        medicao.criar_tabelas(c)
        conn.commit()
        dados = medicao.dados_painel(c)
        if request.args.get('gerar') == '1':
            medicao.salvar_relatorio_semanal(conn)
        c.execute('SELECT semana, gerado_em, markdown FROM relatorios_semanais ORDER BY semana DESC LIMIT 1')
        relatorio = c.fetchone()
    except Exception as e:
        logger.exception('admin_organico')
        erro = str(e)
    finally:
        if conn:
            conn.close()
    return render_template('admin_organico.html', d=dados, relatorio=relatorio, erro=erro,
                           ctr_esperado=medicao.CTR_ESPERADO)


@app.route('/admin/receita')
@admin_required
def admin_receita():
    """Funil do visitante orgânico à compra, MRR e receita por página de entrada."""
    import receita
    dados, erro = {}, None
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute(_TRAF_SQL)
        medicao.criar_tabelas(c)
        conn.commit()
        dados = receita.dados_receita(c)
    except Exception as e:
        logger.exception('admin_receita')
        erro = str(e)
    finally:
        if conn:
            conn.close()
    return render_template('admin_receita.html', d=dados, erro=erro, taxa=receita.taxa)


@app.route('/admin/api/stats')
@admin_required
def admin_api_stats():
    conn = None
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT COUNT(*) AS total FROM users')
        total_users = c.fetchone()['total']
        c.execute('SELECT COUNT(*) AS total FROM users WHERE ativo = TRUE')
        active_users = c.fetchone()['total']
        c.execute('SELECT COUNT(*) AS total FROM pagamentos')
        total_payments = c.fetchone()['total']

        # Count leads and emails across all user schemas
        total_leads = 0
        total_emails = 0
        c.execute('SELECT id, schema_name FROM users WHERE schema_name IS NOT NULL')
        users = c.fetchall()
        for u in users:
            schema = u['schema_name']
            if not re.match(r'^emp_\d+$', schema):
                continue
            try:
                c.execute(psql.SQL('SELECT COUNT(*) AS cnt FROM {}.empresas').format(
                    psql.Identifier(schema)))
                total_leads += c.fetchone()['cnt']
            except Exception:
                conn.rollback()
            try:
                c.execute(psql.SQL(
                    'SELECT COUNT(*) AS cnt FROM {}.empresas '
                    'WHERE email_enviado IS NOT NULL').format(
                    psql.Identifier(schema)))
                total_emails += c.fetchone()['cnt']
            except Exception:
                conn.rollback()
        return jsonify({
            'total_users': total_users,
            'active_users': active_users,
            'total_leads': total_leads,
            'total_emails': total_emails,
            'total_payments': total_payments,
        })
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@app.route('/admin/api/users')
@admin_required
def admin_api_users_list():
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute(
            'SELECT id, email, empresa_nome, website, schema_name, '
            'plano, plano_expira, ativo, criado_em '
            'FROM users ORDER BY id')
        users = c.fetchall()
        result = []
        for u in users:
            row = dict(u)
            # Count leads for this user
            schema = row.get('schema_name')
            lead_count = 0
            if schema and re.match(r'^emp_\d+$', schema):
                try:
                    c.execute(psql.SQL('SELECT COUNT(*) AS cnt FROM {}.empresas').format(
                        psql.Identifier(schema)))
                    lead_count = c.fetchone()['cnt']
                except Exception:
                    conn.rollback()
            row['lead_count'] = lead_count
            _serialize_row(row)
            result.append(row)
        conn.close()
        return jsonify(result)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/admin/api/users/<int:uid>/toggle', methods=['POST'])
@admin_required
def admin_api_toggle_user(uid):
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('UPDATE users SET ativo = NOT ativo WHERE id = %s '
                  'RETURNING ativo', (uid,))
        row = c.fetchone()
        if not row:
            conn.close()
            return jsonify({'error': 'Usuario nao encontrado'}), 404
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'ativo': row['ativo']})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/admin/api/users/<int:uid>/plano', methods=['POST'])
@admin_required
def admin_api_change_plan(uid):
    try:
        data = request.get_json(force=True)
        plano = data.get('plano', 'trial')
        if plano not in ('trial', 'starter', 'pro', 'enterprise'):
            return jsonify({'error': 'Plano invalido'}), 400
        conn = _conn()
        c = conn.cursor()
        c.execute('UPDATE users SET plano = %s WHERE id = %s '
                  'RETURNING id', (plano, uid))
        row = c.fetchone()
        if not row:
            conn.close()
            return jsonify({'error': 'Usuario nao encontrado'}), 404
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'plano': plano})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/admin/api/users/<int:uid>/impersonate', methods=['POST'])
@admin_required
def admin_api_impersonate(uid):
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute('SELECT id, schema_name, sessao_versao FROM users WHERE id = %s', (uid,))
        user = c.fetchone()
        conn.close()
        if not user:
            return jsonify({'error': 'Usuario nao encontrado'}), 404
        session['user_id'] = user['id']
        session['sv'] = user.get('sessao_versao') or 0
        schema = user.get('schema_name') or f'emp_{user["id"]}'
        try:
            _init_user_schema(schema)
        except Exception:
            pass
        return jsonify({'ok': True})
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


@app.route('/admin/api/payments')
@admin_required
def admin_api_payments():
    try:
        conn = _conn()
        c = conn.cursor()
        c.execute(
            'SELECT p.id, p.user_id, p.mp_payment_id, p.status, '
            'p.valor, p.plano, p.criado_em, u.email '
            'FROM pagamentos p '
            'LEFT JOIN users u ON u.id = p.user_id '
            'ORDER BY p.criado_em DESC LIMIT 100')
        rows = c.fetchall()
        conn.close()
        result = []
        for r in rows:
            row = dict(r)
            _serialize_row(row)
            result.append(row)
        return jsonify(result)
    except Exception as e:
        logger.exception(f'{request.path}'); return jsonify({'error': 'Erro interno'}), 500


# =============================================================================
# CRON — Trial lifecycle emails
# =============================================================================

CRON_SECRET = os.environ.get('CRON_SECRET', '')

# Com www: o domínio sem www não tem DNS e os links dos e-mails não abriam
APP_URL = os.environ.get('APP_URL', 'https://www.turbovenda.com.br')


def _send_system_email(to_email, subject, html):
    """Envia email de sistema via Resend API (usa RESEND_API_KEY global)."""
    resend_key = os.environ.get('RESEND_API_KEY', '')
    sender_email = os.environ.get('EMAIL_FROM', 'contato@turbovenda.com.br')
    if not resend_key:
        logger.warning('RESEND_API_KEY nao configurada — email nao enviado')
        return False
    try:
        import requests as http
        payload = {
            'from': f'TurboVenda <{sender_email}>',
            'to': [to_email],
            'subject': subject,
            'html': html,
        }
        r = http.post('https://api.resend.com/emails',
                      headers={'Authorization': f'Bearer {resend_key}',
                               'Content-Type': 'application/json'},
                      json=payload,
                      timeout=15)
        if r.status_code in (200, 201):
            logger.info(f'Email enviado para {to_email}: {subject}')
            return True
        else:
            logger.error(f'Resend erro {r.status_code}: {r.text}')
            return False
    except Exception as e:
        logger.error(f'Erro ao enviar email: {e}')
        return False


def _url_app():
    return APP_URL.rstrip('/')


def _token_descadastro(uid):
    assinatura = _hmac.new(str(app.secret_key).encode(), f'descadastro:{int(uid)}'.encode(),
                           'sha256').hexdigest()[:24]
    return f'{int(uid)}.{assinatura}'


def _link_descadastro(uid):
    return f'{APP_URL}/descadastrar/{_token_descadastro(uid)}'


@app.route('/descadastrar/<token>')
def descadastrar(token):
    """Descadastro em 1 clique (LGPD) dos e-mails de teste e de PIX não pago.
    Avisos sobre um plano pago (vencimento) são transacionais e continuam.
    Token l<id>.<hmac>: lead de isca (sai de toda a sequência daquele e-mail)."""
    import canal_direto as _canal_direto
    pid = _canal_direto.prospect_do_token(token, app.secret_key)
    if pid:   # prospect do canal direto: sai de todos os canais e das próximas listas
        conn = _conn()
        try:
            _canal_direto.registrar_saida(conn.cursor(), pid)
            conn.commit()
        finally:
            conn.close()
        return ('<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
                '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Descadastro — TurboVenda</title>'
                '</head><body style="font-family:Arial,sans-serif;max-width:560px;margin:60px auto;padding:0 20px">'
                '<h1 style="font-size:22px">Pronto, você não vai mais receber mensagens nossas.</h1>'
                '<p>Seu contato saiu da nossa lista em todos os canais (e-mail, WhatsApp e LinkedIn).</p></body></html>')
    lead_id = _sequencias.lead_do_token(token, app.secret_key)
    if lead_id:
        conn = _conn()
        try:
            c = conn.cursor()
            _sequencias.descadastrar(c, lead_id)
            conn.commit()
        finally:
            conn.close()
        _evento('email_unsubscribed', None, origem='isca')
    uid = token.split('.', 1)[0]
    valido = bool(lead_id) or (uid.isascii() and uid.isdigit() and _igual(_token_descadastro(int(uid)), token))
    if valido and lead_id:
        titulo, texto = ('Pronto, você não vai mais receber estes e-mails.',
                         'Saiu da sequência de dicas e ofertas do TurboVenda. Não enviaremos mais nada para este endereço.')
    elif valido:
        conn = _conn()
        try:
            c = conn.cursor()
            c.execute('UPDATE users SET emails_marketing_off = TRUE WHERE id = %s', (int(uid),))
            conn.commit()
        finally:
            conn.close()
        _evento('email_unsubscribed', int(uid))
        titulo, texto = ('Pronto, você não vai mais receber estes e-mails.',
                         'Saiu dos e-mails do teste grátis e dos lembretes de pagamento. '
                         'Avisos sobre um plano pago (como o vencimento) continuam, porque fazem parte do serviço.')
    else:
        titulo, texto = ('Link inválido.', 'Use o link "Não quero mais receber estes e-mails" do e-mail mais recente que você recebeu.')
    return (f'<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f'<title>Descadastro — TurboVenda</title></head>'
            f'<body style="font-family:Arial,sans-serif;background:#0b1220;color:#e2e8f0;display:flex;'
            f'align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px">'
            f'<div style="max-width:480px;background:#0d1526;border-radius:14px;padding:28px">'
            f'<h1 style="font-size:1.3rem;margin:0 0 10px">{titulo}</h1><p style="color:#94a3b8;line-height:1.6">{texto}</p>'
            f'<p><a href="/" style="color:#a5b4fc">Voltar ao TurboVenda</a></p></div></body></html>')


def _link_pagar_email(uid, etapa, plano='starter'):
    """Botão dos e-mails: pagamento em 1 clique, sem login, com a origem."""
    return _url_pagar(uid, plano, f'email_{etapa}')


def _funil_rodar():
    """Uma passada dos e-mails do teste (emails_funil.py). A trava do banco
    impede duas passadas juntas quando um deploy sobrepõe dois containers."""
    if not DATABASE_URL:
        return None
    conn = _conn()
    try:
        c = conn.cursor()
        c.execute('SELECT pg_try_advisory_lock(%s) AS ok', (_FUNIL_TRAVA,))
        if not c.fetchone()['ok']:
            return None
        try:
            res = emails_funil.rodar(conn, _send_system_email, APP_URL,
                                     MP_PLANOS['starter']['valor'],
                                     descadastro=_link_descadastro, link_pagar=_link_pagar_email)
            try:
                res['pagantes'] = emails_funil.rodar_pagantes(
                    conn, _send_system_email, APP_URL,
                    {k: p['valor'] for k, p in MP_PLANOS.items()},
                    descadastro=_link_descadastro, link_pagar=_link_pagar_email)
            except Exception:
                conn.rollback()
                logger.exception('funil: avisos de pagantes falharam')
            try:
                res['reativacao'] = emails_funil.rodar_reativacao(
                    conn, _send_system_email, APP_URL, MP_PLANOS['starter']['valor'],
                    descadastro=_link_descadastro, link_pagar=_link_pagar_email)
            except Exception:
                conn.rollback()
                logger.exception('funil: reativação falhou')
            try:
                res['depoimentos'] = emails_funil.rodar_depoimentos(
                    conn, _send_system_email, APP_URL, descadastro=_link_descadastro)
            except Exception:
                conn.rollback()
                logger.exception('funil: pedidos de depoimento falharam')
            return res
        finally:
            conn.rollback()
            c.execute('SELECT pg_advisory_unlock(%s)', (_FUNIL_TRAVA,))
            conn.commit()
    finally:
        conn.close()


_FUNIL_TRAVA = 7700501   # número fixo da trava do funil no Postgres


def _funil_loop():
    """De hora em hora, só no horário comercial de Brasília: e-mail de venda
    às 3 da manhã vai para o fim da caixa de entrada."""
    time.sleep(120)
    while True:
        hora_br = (_dt.datetime.utcnow() - _dt.timedelta(hours=3)).hour
        if 8 <= hora_br < 20:
            try:
                r = _funil_rodar()
                if r and any(r.values()):
                    logger.info(f'funil de e-mails: {r}')
            except Exception:
                logger.exception('funil de e-mails: falha na passada')
        time.sleep(3600)


if DATABASE_URL and os.environ.get('RAILWAY_ENVIRONMENT_ID'):
    threading.Thread(target=_funil_loop, daemon=True).start()


@app.route('/api/cron/trial-emails')
@limiter.limit("6 per hour")
def cron_trial_emails():
    """Força uma passada do funil agora (o app já roda sozinho de hora em
    hora). Protegido por CRON_SECRET."""
    token = request.headers.get('X-Cron-Secret', '') or request.args.get('token', '')
    if not CRON_SECRET or not token or not _igual(token, CRON_SECRET):
        return jsonify({'error': 'Não autorizado'}), 401
    try:
        r = _funil_rodar()
    except Exception:
        logger.exception('cron trial-emails')
        return jsonify({'error': 'Erro interno'}), 500
    if r is None:
        return jsonify({'ok': False, 'motivo': 'outra passada em andamento'}), 409
    return jsonify({'ok': True, **r})


@app.route('/assinar')
def assinar():
    """Botões de assinar do painel e links antigos dos e-mails: abre a tela de
    pagamento da própria conta (Pix na hora ou cartão), passando pelo login
    só se precisar. Os e-mails novos já levam o link assinado /pagar/<token>."""
    plano = request.args.get('plano', 'starter')
    if plano not in MP_PLANOS:
        plano = 'starter'
    origem = re.sub(r'[^a-z0-9_]', '', (request.args.get('origem') or '').lower())[:40]
    if not session.get('user_id'):
        session['login_next'] = f'/assinar?plano={plano}' + (f'&origem={origem}' if origem else '')
        return redirect(url_for('login'))
    return redirect(_url_pagar(session['user_id'], plano, origem).replace(APP_URL, '', 1))


# =============================================================================
# Crescimento orgânico: iscas, conteúdo, CNAE, painel e jobs
# (rotas_crescimento.py, painel_crescimento.py, jobs_crescimento.py)
# =============================================================================

import rotas_crescimento  # noqa: E402
import jobs_crescimento  # noqa: E402

rotas_crescimento.registrar(sys.modules[__name__])
jobs_crescimento.registrar(sys.modules[__name__])


# =============================================================================
# ENTRY POINT
# =============================================================================

if __name__ == '__main__':
    _init_public_schema()
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
