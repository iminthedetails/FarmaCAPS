# Sugestões de reposição — Fase 03D (RN17)

`ReplenishmentSuggestionService(engine).list_suggestions()` retorna uma tupla
imutável, ordenada pelo ID do produto, com todos os produtos ativos, inclusive
sem lotes. Cada entrada possui o snapshot de estoque, a data civil de São
Paulo, a quantidade pendente, a quantidade sugerida e o estado da avaliação.
Não grava pedidos, não reserva estoque e não substitui a conferência física.

## Regra

Com mínimo e alvo configurados e pedidos válidos:

    quantidade sugerida = max(0, alvo - saldo elegível - pendente encaminhado)

Usa-se o saldo elegível provisório da Fase 03A, não o saldo físico. O mínimo
não é um gatilho adicional para essa fórmula: um produto acima do mínimo mas
abaixo do alvo pode ter sugestão positiva. O alerta de estoque baixo da Fase
03C continua independente. Zero é configuração válida, diferente de NULL.
Essa política precisa de validação operacional antes de uso institucional.

| Estado | Significado |
|---|---|
| SUGGESTED | Quantidade calculada positiva. |
| NO_NEED | Quantidade calculada zero; não representa garantia de disponibilidade. |
| REVIEW_THRESHOLDS | Mínimo ou alvo não configurado; quantidade sugerida None. |
| REVIEW_STALE_REQUEST | Pedido encaminhado com unidade/revisão incompatível; pendente e sugestão None. |

O pendente soma apenas o restante líquido de linhas encaminhadas, incluindo
recebimentos parciais e estornos integrais verificados pelo serviço existente.
Pedidos em rascunho e cancelados não contam, mesmo que tenham recebido itens
anteriormente (as entradas físicas permanecem no ledger). Recebimentos de
lotes bloqueados reduzem o pendente, mas não aumentam saldo elegível. Não
subtrair duas vezes o que já foi recebido. Pedidos encaminhados com revisão
incompatível não são ignorados: exigem revisão manual; esse estado tem
precedência sobre a falta de limiares. Outras falhas de integridade são
propagadas, não convertidas em sugestão zero.

## Consistência

As rotinas internas `_list_product_stock_in_session` e
`_get_pending_quantity_in_session` foram extraídas dos serviços existentes
sem alterar os contratos públicos. O novo serviço compõe as duas em uma
única transação de leitura da mesma conexão, evitando misturar saldo antigo
com pendente novo durante recebimento concorrente. A aritmética usa inteiros
Python, sem SUM SQLite nem conversão para ponto flutuante. Não há alteração
de esquema, de configuração de journal ou de serviços de escrita.

## Limites

- Quantidade sugerida é estimativa momentânea: recalcular antes de criar ou
  encaminhar solicitação. Não há garantia de que o pedido pendente chegará.
- Não inclui demanda futura, prazo de entrega, sazonalidade, tamanho de
  embalagem ou estados físicos ainda não modelados (quarentena/abertura).
- Não prevê vencimentos futuros nem emite ordem de compra, prescrição ou
  solicitação oficial. Não usar como decisão terapêutica.
- Consulta de pendentes por produto e verificação de recebimentos históricos
  ainda não foram submetidas a benchmark de grande volume.
- Em caso de falha de integridade ou bloqueio, não apresentar resultado
  parcial como se fosse uma avaliação bem-sucedida.
