# -*- coding: utf-8 -*-
"""Oferta de entrada, link de pagamento em 1 clique, garantia e prêmio da
indicação.

Em 01/12/2026: 85 testes, 68 vencidos em 30 dias e nenhuma tentativa de
pagamento desde o lançamento. O caminho do e-mail ao Pix passava por login,
painel e um modal que abria no Pro de R$ 297. Daqui saem:

  - 1º mês pela metade para quem nunca pagou (regra 6 do dono: até 50%);
  - link de pagamento assinado, sem login (/pagar/<token>);
  - garantia de 7 dias na 1ª compra, devolvida pelo próprio app;
  - indique e ganhe: 30 dias para quem indicou quando o indicado paga e
    passa da garantia.

Sem banco e sem Flask: as regras ficam testáveis isoladas.
"""
import hmac
from datetime import timedelta

DESCONTO_1O_MES = 0.5
CODIGO_OFERTA = '1mes50'
GARANTIA_DIAS = 7
PREMIO_INDICACAO_DIAS = 30
_TAM_ASSINATURA = 24


def preco(valor_base, primeira_compra):
    """Preço cobrado agora: metade no 1º mês de quem nunca pagou."""
    valor = float(valor_base)
    return round(valor * (1 - DESCONTO_1O_MES), 2) if primeira_compra else valor


def valor_minimo(valor_base, metadata, ja_pagou_antes):
    """Menor valor aceito para liberar o plano. O preço é sempre definido no
    servidor; isto é só a conferência na volta do Mercado Pago."""
    oferta = (metadata or {}).get('oferta') == CODIGO_OFERTA
    return preco(valor_base, oferta and not ja_pagou_antes) - 0.01


def reais(valor):
    """R$ 97 ou R$ 48,50."""
    valor = float(valor)
    if valor.is_integer():
        return f'R$ {valor:.0f}'
    return f'R$ {valor:.2f}'.replace('.', ',')


def _assinatura(segredo, uid):
    return hmac.new(str(segredo).encode(), f'pagar:{int(uid)}'.encode(),
                    'sha256').hexdigest()[:_TAM_ASSINATURA]


def token_pagar(segredo, uid):
    """Token do link de pagamento. Só serve para pagar pela própria conta:
    não mostra e-mail nem nome e não dá acesso ao painel."""
    return f'{int(uid)}.{_assinatura(segredo, uid)}'


def uid_do_token(segredo, token):
    uid, _, assinatura = str(token or '').partition('.')
    if not (uid.isascii() and uid.isdigit() and len(uid) <= 12 and assinatura):
        return None
    if not hmac.compare_digest(assinatura.encode(), _assinatura(segredo, int(uid)).encode()):
        return None
    return int(uid)


def garantia_ate(aplicado_em):
    return aplicado_em + timedelta(days=GARANTIA_DIAS) if aplicado_em else None


def pode_devolver(pagamento, agora, pagamentos_aplicados):
    """Garantia vale para a 1ª compra aprovada, até 7 dias depois de liberada."""
    if not pagamento or pagamento.get('status') != 'approved' or not pagamento.get('aplicado_em'):
        return False
    if pagamentos_aplicados != 1:
        return False
    return agora <= garantia_ate(pagamento['aplicado_em'])
