# Consultas de estoque — 03A

Implementação de leitura para RN03, RN04 e RN05 no escopo do ledger atual.
Não altera esquema, não registra movimentações e não substitui o serviço de escrita.

## API

`StockQueryService(engine, today_provider=...)`:

- `get_lot_stock(lot_id)` — snapshot de um lote.
- `get_product_stock(product_id)` — snapshot de um produto com seus lotes.
- `list_product_stock()` — todos os produtos, inclusive inativos, sem lotes e com saldo zero.

Snapshots congelados, sem objetos ORM expostos, com IDs e revisões de identidade
para preparação de operações posteriores. O saldo é consultado em uma transação
SQLite de leitura, com uma única data civil de `America/Sao_Paulo` por chamada.
O resultado é uma fotografia, não uma reserva: a escrita deve revalidar as condições.

## Quantidades

- `physical_quantity`: soma dos deltas do ledger, incluindo estornos.
- `eligible_quantity`: parte do saldo físico que satisfaz as regras atuais de
  cadastro e validade para consumo.
- `blocked_quantity`: diferença entre físico e elegível; motivos em `blockers`.
  Motivos podem coexistir, mas a quantidade de cada lote é contada apenas uma vez.

A consulta e `StockService` compartilham a função `consumption_blockers`, que
mantém a regra de validade inclusiva e bloqueia produtos inativos, lotes sem
identificação, validade desconhecida, validade obrigatória não confirmada e
lotes vencidos. Saldo zero não é um motivo cadastral de bloqueio.

**Limitação:** ainda não há representação de quarentena, reserva, embalagens
abertas ou prazo após abertura. `eligible_quantity` não é disponibilidade clínica
confirmada nem autorização de consumo. A interface deve apresentar esta limitação.
Não há FEFO, alertas, sugestão de reposição ou autorização nesta fase.

## Integridade e desempenho

Agregação exata em Python, lendo deltas em lotes de linhas; sem SUM/TOTAL SQLite,
sem saldo materializado. Por lote, saldo fora de 0..2**63-1 sinaliza erro de
integridade; totais de um produto podem exceder esse limite (inteiros Python).
Não combinar unidades de produtos distintos. Configurações ausentes de mínimo/alvo
continuam None. Timestamps de recebimento recuperados sem offset são UTC conforme
convenção do banco. A consulta não verifica retrospectivamente toda a trilha de
auditoria nem substitui as verificações de integridade na inicialização (FC-019).
O custo cresce com o histórico; medir com volume representativo antes de otimizar.

## Testes

`tests/integration/test_stock_query_service.py` utiliza bancos temporários criados
via Alembic head com triggers. Exercita elegibilidade comparada ao serviço de
escrita, datas, saldo zero, estornos, overflow, imutabilidade, ausência de escrita,
concorrência de leitura e detecção de saldo inválido. WAL é ativado somente no
teste de leitura concorrente para permitir commit simultâneo; a configuração
padrão da aplicação permanece inalterada.
