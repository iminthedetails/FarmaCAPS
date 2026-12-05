# Indicadores de consumo e perdas — Fase 03E (RN19)

## API

`StockIndicatorService(engine, utc_now_provider=...)` expõe
`get_report(start_date: date, end_date: date) -> StockIndicatorReport`.
O período é inclusivo e contém somente dias civis completos em
`America/Sao_Paulo`: a data final deve preceder a data civil atual. O relógio
injetado deve retornar datetime consciente do fuso. `as_of_utc` é o instante
capturado no início da consulta, não um identificador de snapshot persistido.
O resultado e as linhas são dataclasses imutáveis; `products` é uma tupla em
ordem de ID, inclusive produtos inativos e sem movimentações. Cada linha
identifica produto, nome, concentração, apresentação, unidade base e estado
cadastral atuais. Não somar unidades de produtos distintos.

## Semântica

- `consumption`: INTERNAL_CONSUMPTION + CONSOLIDATED_DISPENSING, em quantidades
  positivas, líquidas dos estornos conhecidos até `as_of_utc`.
- `total_losses`: LOSS + DAMAGE + EXPIRY_DISPOSAL, igualmente líquidas.
  Lote vencido sem baixa não é perda por descarte registrada.
- TRANSFER_OUT, RETURN_OUT e ADJUSTMENT_OUT são campos separados e não entram
  no consumo ou nas perdas. Entradas não entram nesses indicadores.
- Estorno integral conhecido até o instante de cálculo exclui o evento
  original do indicador em sua data original, mesmo se o estorno ocorreu após
  o fim do período. O estorno não gera consumo negativo em seu próprio dia.
  Um relatório recalculado depois pode mudar. Não há fechamento histórico
  persistido ou reconstrução de snapshots de relatórios anteriores.
- `recorded_history_days`: quantidade de dias dentro do intervalo a partir
  do primeiro dia de movimentação registrada do produto (ou zero sem eventos
  até o final do período). Não certifica cobertura real ou dias de atendimento.
- `zero_physical_balance_days`: dias dessa janela cujo saldo físico registrado
  no fim do dia foi zero. Soma todos os deltas, inclusive estornos na data em
  que foram registrados. Não reescreve retrospectivamente o saldo físico.
  Não identifica falta intradiária, saldo elegível, quarentena ou falta real.
- `mean_recorded_consumption_per_day`: fração exata (`Fraction`) do consumo
  líquido pelos dias civis do período. `None` se o primeiro registro for
  posterior ao início ou inexistente até o fim. Zero, se calculável e sem
  consumo líquido, não significa ausência de demanda. Arredondamento somente
  na apresentação futura. Não calcula média em dias de atendimento, cobertura
  de estoque, taxa de perda ou previsão de demanda.

## Limitações explícitas na resposta

- COVERAGE_UNVERIFIED: sempre; a presença de registros não garante a
  completude dos lançamentos nem a existência de inventário inicial confiável.
- ELIGIBILITY_HISTORY_UNAVAILABLE: sempre; não há histórico completo de
  elegibilidade e estados físicos. Saldo físico positivo pode estar bloqueado.
- PARTIAL_RECORDED_HISTORY: histórico registrado insuficiente para cobrir o
  período completo; a média é suprimida.
- ZERO_PHYSICAL_BALANCE_DAYS: ao menos um dia com saldo físico registrado zero.
  Mesmo quando há média, interpretar somente como descrição dos registros.
- NO_RECORDED_CONSUMPTION: nenhum consumo líquido registrado no intervalo.

A regra RN19 não permite interpretar consumo observado como demanda real.
Sem cobertura confirmada, dias de falta e disponibilidade histórica, não
utilizar esta média como previsão automática de reposição. Validar as
convenções de relatórios e períodos com a coordenação de enfermagem.

## Consistência e limites técnicos

Usa a transação de leitura de `StockQueryService` para carregar o catálogo e
os movimentos no mesmo snapshot. Os totais usam inteiros Python e frações,
sem SQL SUM/TOTAL. As linhas são lidas em blocos; agregações diárias ocupam
memória proporcional aos pares produto/data presentes no ledger. Não há
benchmark de histórico extenso. A consulta depende das invariantes do ledger
(inclusive estornos integrais válidos) e não substitui auditoria de integridade
ou autenticação/autorização. Não valida integralmente cada estorno ou evento
de auditoria, não prova a cronologia de relógios e não reconstrói disponibilidade
histórica. Deltas de sinal incompatível ou saldo diário agregado negativo
geram erro de integridade. O teste concorrente usa WAL em banco temporário,
sem mudar a configuração padrão da aplicação. Não executa escrita, não cria
pedidos, não realiza baixas e não contém dados de pacientes.

## Testes

Casos sintéticos em bancos criados pelo Alembic head: intervalo inválido,
fuso, limites inclusivos, isolamento por produto, tipos de saídas, estornos no
mesmo período e posteriores, corte temporal, cobertura parcial, saldo físico
zero, inteiros grandes, leitura sem escrita, concorrência e produto inativo.
