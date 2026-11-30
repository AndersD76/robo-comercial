# -*- coding: utf-8 -*-
"""Ativação e contato humano (Etapa 4 do prompt v2, gargalo teste → pago).

- marcar_contato: grava users.contato_em, o primeiro lead contatado pelo app
  (o evento de ativação proposto em funil.ATIVACAO).
- testes_sem_busca: testes vigentes com termos e nenhum busca do robô
  (o job religa o robô deles).
- fila: quem você deve abordar pessoalmente, com a mensagem pronta. Nada é
  enviado sozinho: o painel mostra, você manda e marca.
"""
import datetime as _dt
import json
import re
from html import escape

_SCHEMA = re.compile(r'^emp_[0-9]+$')

DDL = [
    """CREATE TABLE IF NOT EXISTS contatos_humanos (
        id BIGSERIAL PRIMARY KEY, tipo TEXT NOT NULL, ref TEXT UNIQUE NOT NULL, user_id BIGINT, lead_id BIGINT,
        email TEXT, empresa TEXT, motivo TEXT NOT NULL, prioridade SMALLINT DEFAULT 50, assunto TEXT, mensagem TEXT,
        status TEXT DEFAULT 'pendente', criado_em TIMESTAMPTZ DEFAULT now(), contatado_em TIMESTAMPTZ,
        alertado_em TIMESTAMPTZ)""",
    "CREATE INDEX IF NOT EXISTS idx_contatos_humanos_status ON contatos_humanos (status, prioridade DESC)",
    # a etapa de ativação roda antes da do funil: não depende dela para a coluna
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS contato_em TIMESTAMPTZ",
]
PRIORIDADE_ALERTA = 80   # cota cheia e lead de encaixe alto: alerta na hora


def criar_tabelas(cur):
    for sql in DDL:
        cur.execute(sql)


def _schema(u):
    s = u.get('schema_name') or ''
    return s if _SCHEMA.match(s) else None


def _resumo(cur, schema):
    """leads com contato, contatados e se o robô já buscou (só contagens)."""
    try:
        cur.execute(f"""SELECT COUNT(*) FILTER (WHERE COALESCE(telefone,'') <> '' OR COALESCE(email,'') <> ''
                                                OR COALESCE(whatsapp,'') <> '') AS validos,
                               COUNT(*) FILTER (WHERE COALESCE(status,'novo') NOT IN ('novo','bounce','spam')) AS contatados
                        FROM {schema}.empresas""")
        r = dict(cur.fetchone())
        cur.execute(f'SELECT EXISTS (SELECT 1 FROM {schema}.buscas) AS buscou')
        r['buscou'] = cur.fetchone()['buscou']
        cur.execute(f"SELECT to_regclass('{schema}.interacoes') AS t")
        r['interacao_em'] = None
        if cur.fetchone()['t']:
            cur.execute(f'SELECT MIN(enviado_em) AS em FROM {schema}.interacoes')
            r['interacao_em'] = cur.fetchone()['em']
        return r
    except Exception:
        cur.connection.rollback()
        return None


def marcar_contato(cur, agora=None):
    """users.contato_em = primeiro contato feito pelo app (interação gravada
    ou lead que saiu de "novo"). Só olha quem teve o aha e ainda não tem."""
    agora = agora or _dt.datetime.now(_dt.timezone.utc)
    cur.execute("""SELECT id, schema_name FROM users WHERE aha_em IS NOT NULL AND contato_em IS NULL
                   AND criado_em > now() - interval '120 days'""")
    marcados = 0
    for u in [dict(r) for r in cur.fetchall()]:
        s = _schema(u)
        if not s:
            continue
        r = _resumo(cur, s)
        if r and (r['contatados'] or r['interacao_em']):
            cur.execute('UPDATE users SET contato_em = %s WHERE id = %s AND contato_em IS NULL',
                        (r['interacao_em'] or agora, u['id']))
            marcados += cur.rowcount
    cur.connection.commit()
    return marcados


def testes_sem_busca(cur, horas=2):
    """Testes vigentes, com termos, criados há mais de `horas` e sem nenhuma
    busca do robô (em 30/11/2026: 2 contas de 18 e 19/11)."""
    cur.execute("""SELECT id, schema_name FROM users WHERE plano = 'trial' AND plano_expira > now()
                   AND criado_em < now() - make_interval(hours => %s)""", (horas,))
    saida = []
    for u in [dict(r) for r in cur.fetchall()]:
        s = _schema(u)
        if not s:
            continue
        try:
            cur.execute(f'SELECT EXISTS (SELECT 1 FROM {s}.buscas) AS b')
            if cur.fetchone()['b']:
                continue
            cur.execute(f'SELECT termos_busca FROM {s}.bot_config ORDER BY id DESC LIMIT 1')
            r = cur.fetchone()
            t = (r or {}).get('termos_busca')
            if isinstance(t, str):
                try:
                    t = json.loads(t)
                except ValueError:
                    t = [x for x in t.split('\n') if x.strip()]
            if t:
                saida.append(s)
        except Exception:
            cur.connection.rollback()
    return saida


def _mensagem(tipo, nome, d):
    """Texto para você mandar do seu e-mail (curto, pessoal, sem promessa)."""
    ola = f'Olá{", " + nome if nome else ""}! Aqui é do TurboVenda.'
    if tipo == 'cota':
        return ('Seu robô encontrou os 50 leads do teste',
                f'{ola}\n\nVi que o robô encontrou {d.get("validos", 50)} empresas para você e pausou no limite do teste. '
                'Conseguiu falar com alguma? Se quiser, eu olho a lista com você e te mostro como mandar a primeira '
                'mensagem em lote, ou deixo o Starter liberado para o robô voltar a buscar hoje.\n\n'
                'Posso te ligar 10 minutos amanhã?')
    if tipo == 'sem_contato':
        return ('Seus leads estão esperando a primeira mensagem',
                f'{ola}\n\nO robô já trouxe {d.get("validos", 0)} empresas com telefone ou e-mail, mas nenhuma foi '
                'contatada ainda. Quer que eu escreva com você a primeira abordagem para o seu segmento? Leva 10 minutos.')
    if tipo == 'sem_leads':
        return ('Seu robô ainda não trouxe empresas',
                f'{ola}\n\nVi que o robô ainda não encontrou empresas para você. Quase sempre é a configuração. '
                'Me conta em uma frase o que você vende e para quem, que eu ajusto os termos de busca com você.')
    if tipo == 'fim_teste':
        return ('Seu teste acaba em breve',
                f'{ola}\n\nSeu teste acaba em {d.get("dias", 2)} dia(s) e o robô já encontrou {d.get("validos", 0)} '
                'empresas. Ficou alguma dúvida sobre o plano ou sobre como usar os leads? Respondo por aqui mesmo.')
    if tipo == 'lead_isca':
        return ('Sobre o resultado que você pediu',
                f'{ola}\n\nVi que você usou a ferramenta "{d.get("isca", "")}". Quer que eu mostre como o TurboVenda '
                'encontra empresas desse perfil e faz o primeiro contato? É grátis para testar, sem cartão.')
    return ('TurboVenda', ola)


def _enfileirar(cur, tipo, ref, prioridade, motivo, email, empresa, dados, user_id=None, lead_id=None):
    nome = (empresa or '').split(' ')[0] if empresa else ''
    assunto, texto = _mensagem(tipo, nome, dados)
    cur.execute("""INSERT INTO contatos_humanos (tipo, ref, user_id, lead_id, email, empresa, motivo, prioridade,
                       assunto, mensagem)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (ref) DO NOTHING""",
                (tipo, ref, user_id, lead_id, email, empresa, motivo, prioridade, assunto, texto))
    return cur.rowcount


def montar_fila(cur, agora=None):
    """Testes vigentes (ou que acabaram há até 3 dias) que valem contato humano."""
    agora = agora or _dt.datetime.now(_dt.timezone.utc)
    cur.execute("""SELECT id, email, empresa_nome, schema_name, plano_expira, criado_em, aha_em, contato_em
                   FROM users WHERE plano = 'trial' AND plano_expira > now() - interval '3 days'
                     AND COALESCE(emails_marketing_off, FALSE) = FALSE""")
    novos = 0
    for u in [dict(r) for r in cur.fetchall()]:
        s = _schema(u)
        if not s:
            continue
        r = _resumo(cur, s)
        if not r:
            continue
        expira = u['plano_expira']
        if expira.tzinfo is None:
            expira = expira.replace(tzinfo=_dt.timezone.utc)
        criado = u['criado_em']
        if criado.tzinfo is None:
            criado = criado.replace(tzinfo=_dt.timezone.utc)
        dias = max(0, (expira - agora).days)
        base = {'validos': r['validos'], 'dias': dias}
        if r['validos'] >= 50:
            novos += _enfileirar(cur, 'cota', f"cota:{u['id']}", 95, f"bateu a cota do teste ({r['validos']} leads)",
                                 u['email'], u['empresa_nome'], base, user_id=u['id'])
        elif r['validos'] >= 5 and not r['contatados'] and agora - criado >= _dt.timedelta(days=2):
            novos += _enfileirar(cur, 'sem_contato', f"sem_contato:{u['id']}", 75,
                                 f"{r['validos']} leads e nenhum contatado", u['email'], u['empresa_nome'], base,
                                 user_id=u['id'])
        elif not r['validos'] and agora - criado >= _dt.timedelta(hours=24):
            novos += _enfileirar(cur, 'sem_leads', f"sem_leads:{u['id']}", 70,
                                 'robô sem nenhum lead em 24 h' + ('' if r['buscou'] else ' (nunca buscou)'),
                                 u['email'], u['empresa_nome'], base, user_id=u['id'])
        if 0 < dias <= 2 and r['validos']:
            novos += _enfileirar(cur, 'fim_teste', f"fim_teste:{u['id']}", 85,
                                 f"teste acaba em {dias} dia(s), {r['validos']} leads", u['email'], u['empresa_nome'],
                                 base, user_id=u['id'])
    cur.connection.commit()
    return novos


def alertas_pendentes(cur):
    """Itens de prioridade alta ainda não avisados ao dono."""
    cur.execute("""SELECT id, tipo, email, empresa, motivo, prioridade FROM contatos_humanos
                   WHERE status = 'pendente' AND prioridade >= %s AND alertado_em IS NULL ORDER BY prioridade DESC""",
                (PRIORIDADE_ALERTA,))
    return [dict(r) for r in cur.fetchall()]


def html_alerta(itens):
    linhas = ''.join(f'<li><b>{escape(i["motivo"])}</b>: {escape(i["empresa"] or "")} &lt;{escape(i["email"] or "")}&gt;</li>'
                     for i in itens)
    return (f'<p>{len(itens)} pessoa(s) para contatar agora (prioridade alta):</p><ul>{linhas}</ul>'
            '<p>A mensagem pronta de cada uma está em <a href="https://www.turbovenda.com.br/admin/crescimento#contatar">'
            '/admin/crescimento#contatar</a>. Contato em até 5 minutos úteis converte mais.</p>')


# ---------------------------------------------------------------------------
# Encaixe do lead da isca com o ICP (0 a 100)
# ---------------------------------------------------------------------------
_PROVEDORES = ('gmail.', 'hotmail.', 'outlook.', 'yahoo.', 'live.', 'icloud.', 'bol.', 'uol.', 'terra.')
_ISCAS_FUNDO = {'gerador-icp': 15, 'calculadora-roi': 20, 'diagnostico-prospeccao': 15, 'cadencia-prospeccao': 10,
                'lista-de-empresas': 15, 'gerador-de-mensagem': 15, 'calculadora-cac': 10, 'calculadora-funil': 10}


def encaixe_lead(email, empresa, isca, resultado):
    """Pontos: e-mail corporativo, empresa informada, isca de fundo de funil e
    sinais do resultado (diagnóstico com nota baixa = dor; ROI com saldo)."""
    p = 20
    dominio = (email or '').split('@')[-1].lower()
    if dominio and not dominio.startswith(_PROVEDORES):
        p += 25
    if (empresa or '').strip():
        p += 15
    p += _ISCAS_FUNDO.get(isca, 5)
    dados = (resultado or {}).get('dados') or {}
    if isca == 'diagnostico-prospeccao' and isinstance(dados.get('nota'), (int, float)) and dados['nota'] < 70:
        p += 15
    if isca == 'calculadora-roi' and (dados.get('saldo') or 0) > 0:
        p += 15
    if isca == 'gerador-icp' and (dados.get('empresas') or 0) >= 100:
        p += 10
    return max(0, min(100, p))
