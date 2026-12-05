# Sugestão de lotes PVPS/FEFO — 03B

Implementação de consulta da RN07, limitada ao saldo por lote do modelo atual.
Não realiza baixa, reserva, prescrição, dispensação individual ou autorização.

## API

```python
from farmacaps.application.fefo_service import FefoService
from farmacaps.application.stock_query_service import StockQueryService

fefo = FefoService(StockQueryService(engine))
plan = fefo.suggest_consumption(product_id, requested_quantity)
```

`engine` é o engine SQLite existente; `product_id` é o identificador cadastral;
`requested_quantity` é uma quantidade na unidade básica, inteira positiva de
até 2**63-1. A consulta propaga os erros do StockQueryService.

`FefoPlan` e `FefoAllocation` são snapshots congelados. O plano informa produto,
unidade, data civil de referência, quantidade solicitada, saldo físico e elegível,
alocações por lote, quantidade alocada, quantidade faltante e indicador `complete`.
Cada alocação conserva o snapshot do lote, incluindo suas revisões cadastrais.

## Ordenação

Somente lotes com saldo elegível positivo participam. Ordenar por:

1. Validade confirmada crescente (incluindo o dia impresso, conforme RN05).
2. Data/hora de recebimento crescente para lotes com a mesma validade.
3. ID crescente para desempate.

Lotes com validade não aplicável ficam depois dos lotes datados, e são ordenados
por recebimento e ID. Recebimento desconhecido fica por último dentro do grupo
de mesma validade; nenhuma data é inventada. Essas são convenções determinísticas
para a implementação inicial; deverão ser validadas com a coordenação.

A sugestão aloca até o necessário de cada lote. Se não houver saldo elegível
suficiente, retorna plano incompleto com falta explícita, nunca uma saída automática.
`plan.movement_items()` prepara itens negativos de um plano completo, preservando
as revisões capturadas, e rejeita planos incompletos com
`InsufficientEligibleStockError`. Não registra uma movimentação.

## Confirmação e limites

O plano é calculado a partir de uma única leitura consistente do StockQueryService,
com a mesma regra de elegibilidade do StockService. É uma fotografia, não uma
reserva. A futura interface deve solicitar confirmação dos lotes físicos pelo
operador. StockService revalida saldo, validade, elegibilidade e identidade
cadastral na gravação. Não existe garantia de que a ordem sugerida permaneça ótima
até a confirmação (por exemplo, após a entrada de outro lote com validade menor).
A política de justificativa de divergências da RN07, a apresentação de sugestões
atualizadas e a autorização por perfil ficam pendentes da integração operacional.

Não há controle de quarentena, embalagens abertas ou prazo após abertura.
Elegibilidade permanece provisória e não equivale a disponibilidade clínica.
Nenhum dado de paciente é utilizado. Nenhuma alteração de esquema ou dependência.

## Testes

`tests/integration/test_fefo_service.py` utiliza bancos temporários migrados até
Alembic head e dados sintéticos. Cobre ordem, desempates, elegibilidade, faltas,
validação de entrada, limites inteiros, imutabilidade, ausência de escrita e
revalidação real de saldo e validade no StockService.
