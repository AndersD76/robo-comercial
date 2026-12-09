# -*- coding: utf-8 -*-
"""Primeira busca entregue no cadastro e amostra pública das páginas de
segmento x cidade (ciclo tv-paginas-vendedor, 08/12/2026).

Por quê: a busca orgânica trazia quem procura UMA empresa ("construtora",
"consulta cnpj") para as páginas /empresas/<segmento>/<cidade>, não quem quer
vender para elas. As páginas passaram a falar com quem vende ("Lista de
construtoras em Passo Fundo para prospecção") e o botão "Baixe 20 contatos
grátis" leva ao cadastro com o segmento e a cidade preenchidos. Assim que a
conta nasce, os contatos daquele recorte já estão no painel.

Regras (LGPD e qualidade):
  - página pública: só NOMES de empresas e contagens; telefone e e-mail nunca;
  - empresário individual (MEI: razão social "12.345.678 NOME DA PESSOA" ou
    terminada em CPF) não entra nem na amostra nem na entrega: o nome e o
    contato ali são de uma pessoa;
  - telefone que aparece em mais de uma empresa da base é quase sempre do
    contador (23% dos telefones da Receita): não é entregue;
  - e-mail repetido entre as candidatas, idem;
  - quem pediu para sair das nossas listas (prospects_saida) fica de fora.

Sem Flask e sem banco: o app passa as linhas e as contagens, e as regras
ficam testáveis isoladas (tests/test_paginas_vendedor.py).
"""
import re

LIMITE_ENTREGA = 20
CANDIDATOS = 80          # linhas lidas da base para escolher as 20
AMOSTRA_NOMES = 12       # nomes mostrados na página pública
FONTE = 'receita'        # coluna empresas.fonte do lead entregue

_MEI = re.compile(r'^\s*\d{2}\.?\d{3}\.?\d{3}\s')
_CPF_NO_FIM = re.compile(r'\d{3}\.?\d{3}\.?\d{3}-?\d{2}\s*$')
_EMAIL = re.compile(r'^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$')
# Ordem de preferência: empresa maior primeiro (vende mais, decide com
# processo), depois a mais antiga (sobreviveu, tem caixa)
_PESO_PORTE = {'05': 0, '03': 1, '01': 2}


def e_pessoa(razao_social):
    """Razão social de empresário individual: tem o nome e o CPF de alguém."""
    r = str(razao_social or '')
    return bool(_MEI.match(r) or _CPF_NO_FIM.search(r))


def nome_exibido(linha):
    """Nome fantasia, se houver; senão a razão social. Só o nome."""
    return ' '.join(str(linha.get('nome_fantasia') or linha.get('razao_social') or '').split())


def ordenar(linhas):
    return sorted(linhas, key=lambda r: (_PESO_PORTE.get(str(r.get('porte') or ''), 3),
                                         str(r.get('data_abertura') or '9999'),
                                         str(r.get('cnpj_basico') or '')))


def amostra_nomes(linhas, limite=AMOSTRA_NOMES):
    """Até `limite` nomes de empresas (sem pessoa física), sem repetir."""
    nomes, vistos = [], set()
    for r in ordenar(linhas):
        if e_pessoa(r.get('razao_social')):
            continue
        nome = nome_exibido(r)
        chave = nome.lower()
        if not nome or chave in vistos or len(nome) < 3:
            continue
        vistos.add(chave)
        nomes.append(nome)
        if len(nomes) >= limite:
            break
    return nomes


def _telefone(valor):
    v = ' '.join(str(valor or '').split())
    return v if len(re.sub(r'\D', '', v)) >= 10 else ''


def _email(valor):
    e = str(valor or '').strip().lower()
    return e if _EMAIL.match(e) and len(e) <= 120 else ''


def telefones_para_conferir(candidatos):
    """Telefones das candidatas, para o app contar em quantas empresas da base
    cada um aparece (um só SELECT, pelo índice de telefone)."""
    tels = []
    for r in candidatos:
        for campo in ('telefone', 'telefone2'):
            t = _telefone(r.get(campo))
            if t and t not in tels:
                tels.append(t)
    return tels


def selecionar(candidatos, uso_telefone, saida=frozenset(), limite=LIMITE_ENTREGA):
    """Os contatos que podem ser entregues, já no formato da tabela empresas.

    candidatos: linhas de empresas_publicas do recorte (cnpj_basico, cnpj,
      razao_social, nome_fantasia, municipio, uf, bairro, cnae_principal,
      porte, data_abertura, telefone, telefone2, email);
    uso_telefone: {telefone: em quantas empresas da base ele aparece};
    saida: chaves 'cnpj:<raiz>' e 'email:<e-mail>' de quem pediu para sair.
    """
    emails = {}
    for r in candidatos:
        e = _email(r.get('email'))
        if e:
            emails[e] = emails.get(e, 0) + 1
    escolhidos, vistos = [], set()
    for r in ordenar(candidatos):
        if len(escolhidos) >= limite:
            break
        raiz = str(r.get('cnpj_basico') or '')
        if e_pessoa(r.get('razao_social')) or (raiz and f'cnpj:{raiz}' in saida) or raiz in vistos:
            continue
        tels = [t for t in (_telefone(r.get('telefone')), _telefone(r.get('telefone2')))
                if t and uso_telefone.get(t, 1) <= 1]
        e = _email(r.get('email'))
        if e and (emails.get(e, 0) > 1 or f'email:{e}' in saida):
            e = ''
        if not tels and not e:
            continue
        nome = nome_exibido(r)
        if not nome:
            continue
        vistos.add(raiz)
        cnpj = re.sub(r'\D', '', str(r.get('cnpj') or ''))
        escolhidos.append({
            'cnpj': cnpj if len(cnpj) == 14 else None,
            'razao_social': ' '.join(str(r.get('razao_social') or '').split()) or None,
            'nome_fantasia': nome.title() if nome.isupper() else nome,
            'segmento': str(r.get('cnae_principal') or '') or None,
            'porte': str(r.get('porte') or '') or None,
            'cidade': r.get('municipio_exibicao') or r.get('municipio'),
            'estado': r.get('uf'),
            'endereco': (f"Bairro {r['bairro']}" if r.get('bairro') else None),
            'telefone': tels[0] if tels else None,
            'telefone2': tels[1] if len(tels) > 1 else None,
            'email': e or None,
            'fonte': FONTE,
        })
    return escolhidos


def resumo_publico(total, com_contato_proprio, novas_5anos, porte_top, bairro_top,
                   posicao_uf, cidades_uf, total_uf):
    """Números da página (todos contados na base, nada estimado). Cada página
    tem a sua combinação: posição da cidade no estado e parcela do estado."""
    def pct(parte, todo):
        return round(100 * parte / todo) if todo else 0
    return {
        'total': total,
        'com_contato': com_contato_proprio,
        'pct_contato': pct(com_contato_proprio, total),
        'novas_5anos': novas_5anos,
        'pct_novas': pct(novas_5anos, total),
        'porte_top': porte_top,
        'pct_porte': pct(porte_top['n'], total) if porte_top else 0,
        'bairro_top': bairro_top,
        'posicao_uf': posicao_uf,
        'cidades_uf': cidades_uf,
        'pct_uf': pct(total, total_uf),
    }


def texto_botao(contatos):
    """'Baixe 20 contatos grátis' quando a base tem os 20 para entregar."""
    if contatos >= LIMITE_ENTREGA:
        return f'Baixe {LIMITE_ENTREGA} contatos grátis'
    if contatos > 1:
        return f'Baixe {contatos} contatos grátis'
    if contatos == 1:
        return 'Baixe 1 contato grátis'
    return 'Testar grátis com estas empresas'
