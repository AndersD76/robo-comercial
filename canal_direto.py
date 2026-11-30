# -*- coding: utf-8 -*-
"""Canal direto (Etapa 11 do prompt v2): prospects do TurboVenda tirados da
base pública da Receita (empresas que vendem para outras empresas), com
pontuação de encaixe, mensagens prontas por segmento e canal e sequência de
follow-up. NADA é enviado pelo app: o painel mostra, você envia e marca.

Base legal (LGPD, art. 7º, IX e art. 10): legítimo interesse do controlador
em oferecer a empresas um serviço ligado à atividade delas, com dados de
cadastro público de pessoa jurídica (CNPJ), só os necessários (empresa,
cidade, CNAE, contato comercial e, quando há, o nome do sócio que consta no
CNPJ), transparência na primeira mensagem (quem somos e de onde veio o
contato) e saída em 1 clique em toda mensagem.
"""
import hashlib
import hmac
import os
import re
from urllib.parse import quote, urlencode

BASE_LEGAL = ('Legítimo interesse (LGPD, art. 7º, IX e art. 10): oferta de serviço B2B ligado à atividade da empresa, '
              'com dados públicos do CNPJ (Receita Federal) restritos ao necessário; a primeira mensagem diz quem somos e '
              'de onde veio o contato; toda mensagem tem saída em 1 clique; pedido de saída vale para todos os canais.')
SITE = 'https://www.turbovenda.com.br'
UF_PESO = {'RS': 15, 'SC': 10, 'PR': 10, 'SP': 6, 'MG': 6, 'GO': 4, 'MT': 4, 'MS': 4, 'RJ': 4, 'ES': 4}
PORTE_PESO = {'05': 20, '03': 15, '01': 5}
_PROVEDORES = ('gmail.', 'hotmail.', 'outlook.', 'yahoo.', 'live.', 'icloud.', 'bol.', 'uol.', 'terra.')
FOLLOWUP_DIAS = [0, 2, 5, 10]

DDL = [
    """CREATE TABLE IF NOT EXISTS prospects (
        id BIGSERIAL PRIMARY KEY, cnpj_basico TEXT UNIQUE NOT NULL, empresa TEXT, municipio TEXT, uf TEXT,
        cnae TEXT, segmento TEXT, porte TEXT, email TEXT, telefone TEXT, socio_nome TEXT, encaixe SMALLINT,
        status TEXT DEFAULT 'novo', passo SMALLINT DEFAULT 0, proximo_em TIMESTAMPTZ, canal TEXT,
        criado_em TIMESTAMPTZ DEFAULT now(), atualizado_em TIMESTAMPTZ DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS idx_prospects_fila ON prospects (status, encaixe DESC)",
    """CREATE TABLE IF NOT EXISTS prospects_saida (
        chave TEXT PRIMARY KEY, em TIMESTAMPTZ DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS parcerias (
        id BIGSERIAL PRIMARY KEY, nome TEXT NOT NULL, url TEXT UNIQUE NOT NULL, tipo TEXT, proposta TEXT,
        mensagem TEXT, status TEXT DEFAULT 'novo', atualizado_em TIMESTAMPTZ DEFAULT now())""",
]


def criar_tabelas(cur):
    for sql in DDL:
        cur.execute(sql)


def encaixe(p):
    """0 a 100: porte, e-mail corporativo, sócio identificado, telefone, UF."""
    pts = 20 + PORTE_PESO.get(p.get('porte') or '', 0)
    dom = (p.get('email') or '').split('@')[-1].lower()
    if dom and not dom.startswith(_PROVEDORES):
        pts += 20
    if (p.get('socio_nome') or '').strip():
        pts += 15
    if (p.get('telefone') or '').strip():
        pts += 10
    pts += UF_PESO.get(p.get('uf') or '', 0)
    return max(0, min(100, pts))


def token_saida(pid, segredo):
    assinatura = hmac.new(str(segredo).encode(), f'prospect:{int(pid)}'.encode(), hashlib.sha256).hexdigest()[:24]
    return f'p{int(pid)}.{assinatura}'


def prospect_do_token(token, segredo):
    m = re.fullmatch(r'p([0-9]{1,12})\.[0-9a-f]{24}', token or '')   # [0-9]: \d aceita dígito não ASCII
    if not m:
        return None
    pid = int(m.group(1))
    return pid if hmac.compare_digest(token_saida(pid, segredo), token) else None


def _chaves_saida(p):
    return [x for x in (f"cnpj:{p.get('cnpj_basico')}", f"email:{(p.get('email') or '').lower()}") if not x.endswith(':')]


def gerar(cur, segmentos, por_segmento=12, limite=500):
    """Escolhe prospects dos segmentos B2B (empresas que vendem para outras
    empresas), ativos, com e-mail; pula quem pediu para sair. Devolve quantos
    entraram."""
    cur.execute('SELECT chave FROM prospects_saida')
    fora = {r['chave'] for r in cur.fetchall()}
    cur.execute('SELECT COUNT(*) AS n FROM prospects')
    ja = cur.fetchone()['n']
    novos = 0
    for seg in segmentos:
        if ja + novos >= limite:
            break
        cur.execute("""SELECT cnpj_basico, COALESCE(NULLIF(nome_fantasia, ''), razao_social) AS empresa, municipio, uf,
                              cnae_principal AS cnae, porte, email, telefone, socio_nome
                       FROM empresas_publicas
                       WHERE cnae_principal = %s AND situacao = '02' AND COALESCE(email, '') <> ''
                         AND porte IN ('03', '05', '01') AND uf = ANY(%s)
                       ORDER BY (porte = '05') DESC, (porte = '03') DESC, (COALESCE(socio_nome, '') <> '') DESC,
                                data_abertura LIMIT %s""",
                    (seg['codigo'], list(UF_PESO), por_segmento * 4))
        candidatos = [dict(r) for r in cur.fetchall()]
        for c in candidatos:
            c['encaixe'] = encaixe(c)
        candidatos.sort(key=lambda x: -x['encaixe'])
        entraram = 0
        for c in candidatos:
            if entraram >= por_segmento or any(k in fora for k in _chaves_saida(c)):
                continue
            cur.execute("""INSERT INTO prospects (cnpj_basico, empresa, municipio, uf, cnae, segmento, porte, email, telefone,
                               socio_nome, encaixe, proximo_em)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()) ON CONFLICT (cnpj_basico) DO NOTHING""",
                        (c['cnpj_basico'], (c['empresa'] or '')[:160], c['municipio'], c['uf'], c['cnae'], seg['slug'],
                         c['porte'], c['email'].strip().lower()[:200], (c['telefone'] or '')[:40],
                         (c['socio_nome'] or '')[:120], c['encaixe']))
            entraram += cur.rowcount
        novos += entraram
    cur.connection.commit()
    return novos


def _primeiro_nome(nome):
    p = (nome or '').strip().split()
    return p[0].capitalize() if p else ''


def link(p, segmento_label):
    q = {'utm_source': 'outbound', 'utm_medium': 'outbound', 'utm_campaign': p.get('segmento') or 'geral'}
    return f'{SITE}/ferramentas/diagnostico-de-prospeccao?{urlencode(q)}'


def assinar(texto):
    """[seu nome] vira AUTOR_NOME quando está definido (Railway)."""
    nome = os.environ.get('AUTOR_NOME', '').strip()
    return texto.replace('[seu nome]', nome) if nome else texto


def link_whatsapp(telefone, texto):
    """wa.me com a mensagem pronta (abre no celular ou no WhatsApp Web).
    Só número brasileiro com DDD: 10 dígitos (fixo, pode ter WhatsApp
    Business) ou 11 com 9 (celular)."""
    d = re.sub(r'\D', '', telefone or '')
    if d.startswith('55') and len(d) in (12, 13):
        d = d[2:]
    if len(d) == 11 and d[2] == '9' or len(d) == 10 and d[2] in '2345':
        return f'https://wa.me/55{d}?text={quote(texto)}'
    return None


def link_email(email, assunto, corpo):
    """mailto: abre o seu programa de e-mail com destinatário, assunto e texto."""
    if not email or '@' not in email:
        return None
    return f'mailto:{quote(email.strip(), safe="@")}?subject={quote(assunto)}&body={quote(corpo)}'


def link_linkedin(p):
    """Busca do sócio (ou da empresa) no LinkedIn: o perfil certo é você que escolhe."""
    quem = ' '.join(x for x in ((p.get('socio_nome') or '').title(), p.get('empresa') or '') if x).strip()
    if not quem:
        return None
    tipo = 'people' if p.get('socio_nome') else 'companies'
    return f'https://www.linkedin.com/search/results/{tipo}/?keywords={quote(quem)}'


def mensagens(p, segmento_label, cidade, segredo):
    """Textos dos 4 toques (D+0, D+2, D+5, D+10) por canal. Curtos, honestos,
    com a isca como porta de entrada e a saída em 1 clique."""
    nome = _primeiro_nome(p.get('socio_nome'))
    ola = f'Olá, {nome}!' if nome else 'Olá!'
    emp = p.get('empresa') or 'sua empresa'
    seg = (segmento_label or 'o seu segmento').lower()
    url = link(p, segmento_label)
    sair = f'{SITE}/descadastrar/{token_saida(p["id"], segredo)}'
    rodape_email = (f'\n\nVi o contato da {emp} no cadastro público do CNPJ (Receita Federal). '
                    f'Se não quiser receber mais mensagens nossas, é só clicar: {sair}')
    rodape_curto = f'\n\n(Se preferir não receber mais, responda SAIR ou clique: {sair})'
    msgs = {
        'whatsapp': [
            f'{ola} Aqui é [seu nome], do TurboVenda. Ajudo empresas de {seg} em {cidade} a encontrar novos clientes '
            f'e fazer o primeiro contato sem montar lista na mão. Posso te mandar um diagnóstico grátis de 2 minutos '
            f'da prospecção da {emp}?{rodape_curto}',
            f'{ola} Deixo o link do diagnóstico, caso ajude: {url}. Ele mostra a nota da prospecção e os 3 pontos a '
            f'corrigir primeiro.{rodape_curto}',
            f'{ola} Uma ideia rápida: quem vende para empresas costuma perder venda no follow-up, não na lista. '
            f'Se quiser, te mostro em 10 minutos como o robô faz o primeiro contato por você.{rodape_curto}',
            f'{ola} Vou encerrar por aqui para não incomodar. Se um dia quiser testar, são 50 leads grátis, sem '
            f'cartão: {SITE}/cadastro?utm_source=outbound&utm_medium=outbound&utm_campaign={p.get("segmento") or "geral"}'
            f'{rodape_curto}',
        ],
        'email': [
            (f'{emp}: novos clientes em {cidade}',
             f'{ola}\n\nSou [seu nome], do TurboVenda, um software brasileiro de prospecção B2B. Ele encontra empresas '
             f'do perfil que compra de você na base pública da Receita, completa telefone, e-mail e o sócio que decide, '
             f'e faz o primeiro contato.\n\nPara empresas de {seg}, o começo mais útil costuma ser um diagnóstico rápido: '
             f'{url}\n\nFaz sentido conversar 10 minutos esta semana?{rodape_email}'),
            (f'Re: {emp}: novos clientes em {cidade}',
             f'{ola}\n\nVoltando ao meu e-mail: o diagnóstico leva 2 minutos e dá a nota da prospecção com os 3 pontos '
             f'a corrigir primeiro ({url}). Posso te ajudar a ler o resultado.{rodape_email}'),
            ('Uma pergunta rápida',
             f'{ola}\n\nHoje, quem faz a prospecção na {emp}: você, um vendedor ou ninguém em tempo integral? '
             f'Pergunto porque é aí que o robô mais ajuda.{rodape_email}'),
            ('Posso fechar seu contato?',
             f'{ola}\n\nNão quero insistir. Se prospecção não é prioridade agora, tudo bem. Se quiser testar depois, '
             f'são 50 leads grátis, sem cartão: {SITE}/cadastro?utm_source=outbound&utm_medium=outbound'
             f'&utm_campaign={p.get("segmento") or "geral"}{rodape_email}'),
        ],
        'linkedin': [
            f'{ola} Trabalho com prospecção B2B para empresas de {seg} em {cidade}. Gostaria de me conectar.',
            f'{ola} Obrigado por conectar. Fiz um diagnóstico grátis de prospecção B2B, 2 minutos: {url}. '
            'Se quiser, comento o resultado com você.',
            f'{ola} Pergunta curiosa: a {emp} prospecta clientes de forma ativa hoje ou depende de indicação?',
            f'{ola} Encerro por aqui. Se um dia quiser testar o robô, são 50 leads grátis. Abraço!',
        ],
    }
    return {'whatsapp': [assinar(t) for t in msgs['whatsapp']],
            'email': [(a, assinar(t)) for a, t in msgs['email']],
            'linkedin': [assinar(t) for t in msgs['linkedin']]}


def registrar_saida(cur, pid):
    """Pediu para sair: sai da fila e entra na lista de supressão (por CNPJ e
    por e-mail), valendo para qualquer canal e para as próximas listas."""
    cur.execute('SELECT cnpj_basico, email FROM prospects WHERE id = %s', (pid,))
    r = cur.fetchone()
    if not r:
        return False
    for chave in _chaves_saida(dict(r)):
        cur.execute('INSERT INTO prospects_saida (chave) VALUES (%s) ON CONFLICT DO NOTHING', (chave,))
    cur.execute("UPDATE prospects SET status = 'optout', proximo_em = NULL, atualizado_em = now() WHERE id = %s", (pid,))
    return True


def avancar(cur, pid, status, agora_sql='now()'):
    """Você marcou no painel: enviado avança o passo e agenda o próximo toque."""
    cur.execute('SELECT passo FROM prospects WHERE id = %s', (pid,))
    r = cur.fetchone()
    if not r:
        return
    if status == 'enviado':
        passo = min(len(FOLLOWUP_DIAS), (r['passo'] or 0) + 1)
        proximo = FOLLOWUP_DIAS[passo] if passo < len(FOLLOWUP_DIAS) else None
        cur.execute(f"""UPDATE prospects SET status = 'enviado', passo = %s, atualizado_em = now(),
                        proximo_em = CASE WHEN %s IS NULL THEN NULL ELSE {agora_sql} + make_interval(days => %s) END
                        WHERE id = %s""", (passo, proximo, (proximo or 0) - FOLLOWUP_DIAS[passo - 1], pid))
    else:
        cur.execute("""UPDATE prospects SET status = %s, atualizado_em = now(),
                       proximo_em = CASE WHEN %s IN ('respondeu', 'demo', 'teste', 'pagante', 'descartado') THEN NULL
                                         ELSE proximo_em END WHERE id = %s""", (status, status, pid))


PARCERIAS = [
    ('Fenacon (federação das empresas de serviços contábeis)', 'https://fenacon.org.br', 'contabilidade'),
    ('Sescon-SP', 'https://www.sescon.org.br', 'contabilidade'),
    ('Sescon-RS', 'https://www.sesconrs.com.br', 'contabilidade'),
    ('Sebrae RS', 'https://sebrae.com.br/sites/PortalSebrae/ufs/rs', 'apoio a PME'),
    ('Sebrae SC', 'https://sebrae.com.br/sites/PortalSebrae/ufs/sc', 'apoio a PME'),
    ('Sebrae PR', 'https://sebrae.com.br/sites/PortalSebrae/ufs/pr', 'apoio a PME'),
    ('CORE-RS', 'https://www.core-rs.org.br', 'representantes comerciais'),
    ('CORE-SC', 'https://coresc.org.br', 'representantes comerciais'),
    ('CORE-PR', 'https://www.corepr.org.br', 'representantes comerciais'),
    ('CORE-SP', 'https://core-sp.org.br', 'representantes comerciais'),
    ('Federasul', 'https://www.federasul.com.br', 'associação comercial'),
    ('FACISC', 'https://facisc.org.br', 'associação comercial'),
    ('Faciap', 'https://faciap.org.br', 'associação comercial'),
    ('CIC Caxias do Sul', 'https://www.cic-caxias.com.br', 'associação comercial'),
    ('CNDL', 'https://www.cndl.org.br', 'comércio'),
    ('FIERGS', 'https://www.fiergs.org.br', 'indústria'),
    ('FIESC', 'https://fiesc.com.br', 'indústria'),
    ('ACATE', 'https://www.acate.com.br', 'tecnologia'),
    ('UPF Parque', 'https://www.upf.br/upfparque', 'inovação regional'),
    ('ABAD (atacadistas e distribuidores)', 'https://www.abad.com.br', 'distribuição'),
]
PROPOSTAS = {
    'contabilidade': ('Indicação para clientes do escritório: diagnóstico de prospecção grátis e teste de 50 leads; '
                      'o escritório ganha um material de valor para clientes que querem vender mais.'),
    'representantes comerciais': ('Conteúdo para representantes: como montar lista e cadência com dados públicos; '
                                  'condição de teste para associados.'),
    'associação comercial': ('Palestra/webinar de 30 min sobre prospecção B2B com dados públicos para associados, '
                             'com o diagnóstico como material; teste grátis para associados.'),
}


def mensagem_parceria(nome, tipo):
    proposta = PROPOSTAS.get(tipo, 'Material gratuito para associados (diagnóstico de prospecção, relatório de empresas '
                                   'ativas por estado e ferramentas grátis) e teste do TurboVenda.')
    return (f'Olá, equipe {nome}.\n\nSou [seu nome], do TurboVenda, software brasileiro de prospecção B2B de Passo '
            f'Fundo/RS. Proposta: {proposta}\n\nMateriais: {SITE}/ferramentas e {SITE}/dados/empresas-ativas-no-brasil.\n\n'
            'Podemos conversar 20 minutos?'), proposta


def semear_parcerias(cur):
    n = 0
    for nome, url, tipo in PARCERIAS:
        texto, proposta = mensagem_parceria(nome, tipo)
        cur.execute("""INSERT INTO parcerias (nome, url, tipo, proposta, mensagem) VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (url) DO NOTHING""", (nome, url, tipo, proposta, texto))
        n += cur.rowcount
    cur.connection.commit()
    return n
