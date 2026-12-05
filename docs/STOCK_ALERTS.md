# Alertas de estoque — Fase 03C

## Escopo

`StockAlertService(StockQueryService(engine)).list_alerts()` retorna uma tupla
imutável de condições atuais. A consulta usa um único snapshot de estoque e uma
única data civil de São Paulo por chamada, sem realizar escritas. Cada alerta
inclui o snapshot do produto, unidade básica, saldo físico e elegível, e, quando
aplicável, ID do lote e dias até o vencimento. Não é um registro de eventos.

## Condições (RN15)

| Tipo | Critério |
|---|---|
| EXPIRED | Lote com saldo físico positivo e validade confirmada anterior à data civil atual. |
| EXPIRING | Lote com saldo físico positivo e validade confirmada entre hoje e o maior limiar, inclusive. |
| UNKNOWN_EXPIRY | Saldo físico positivo e validade desconhecida ou obrigatória sem data. |
| LOW_STOCK | Produto ativo com mínimo configurado e saldo elegível menor ou igual ao mínimo, inclusive zero. |
| MIN_STOCK_UNCONFIGURED | Produto ativo cujo mínimo não está configurado (NULL). Não inferir mínimo. |

Os limiares propostos são 7, 30, 60 e 90 dias; somente a menor faixa aplicável
é emitida para cada lote, inclusive no dia de validade (ainda não vencido).
`expiry_thresholds` aceita uma tupla não vazia de inteiros não negativos em
ordem estritamente crescente. Os limiares e o critério inclusivo de estoque
mínimo precisam de homologação. Lotes sem validade aplicável não emitem alerta
por data. Produtos inativos continuam sujeitos a alertas de validade enquanto
tiverem estoque físico, mas não a alertas de mínimo.

A chave de condição é `(kind, product_id, lot_id)`; alertas por produto têm
`lot_id=None`. A chave permanece estável entre faixas de vencimento, mas
vencimento efetivo é outro tipo de condição. Ordem: vencidos, validade
indeterminada, próximos de vencer, estoque baixo e mínimo não configurado;
por dias até vencimento e IDs dentro de cada tipo.

## Limites e integração futura (RN16)

- Não há persistência de alertas, ciclos, ciência, resolução ou notificações.
- A futura interface deve recalcular na abertura, após operações e em intervalo
  configurado (proposta: 15 minutos). Não executar ações automáticas nem
  prometer notificações com o computador desligado.
- Ler um alerta não resolve a condição; não há mecanismo de ocultação.
- O saldo elegível é provisório: quarentena e embalagens abertas não são
  modeladas. Não equivale a disponibilidade clínica ou autorização de consumo.
- Não há descarte automático, pedidos automáticos ou decisões terapêuticas.
- A consulta usa os mesmos bloqueios de elegibilidade da Fase 03A; validade
  desconhecida é sinalizada inclusive quando não é obrigatória, pois UNKNOWN
  e NOT_APPLICABLE são estados diferentes.
