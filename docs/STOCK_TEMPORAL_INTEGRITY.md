# Integridade temporal do estoque — Fase 03G

## Política provisória (FC-020 e FC-021)

- Cada nova movimentação captura um instante UTC consciente de fuso, dentro da
  transação de escrita BEGIN IMMEDIATE, após obter o bloqueio e antes da validação
  de elegibilidade. A data civil padrão é derivada desse mesmo instante em
  America/Sao_Paulo. O cabeçalho e o evento de auditoria recebem o mesmo timestamp.
- A validade é inclusiva: o lote pode ser consumido na data de vencimento,
  observadas as demais regras. O descarte por vencimento exige data posterior.
- Antes de gravar, consultar a maior data de movimentação existente, não apenas
  a última ID. A referência inclui todos os produtos e tipos de movimentação.
  Instantes anteriores são recusados com StockClockError (subclasse de
  InvalidMovementError), sem alterar saldo, auditoria ou chave de operação.
  Instantes iguais são permitidos; a resolução do relógio pode ser insuficiente
  para distinguir operações consecutivas.
- Estorno nunca pode anteceder a movimentação original nem o máximo do ledger.
- Repetições idempotentes válidas não dependem do relógio e não criam eventos.
- A proteção persiste entre instâncias, processos e reinícios porque a referência
  é consultada no próprio banco sob o bloqueio de escrita. O armazenamento usa
  a convenção existente de timestamps UTC canônicos do SQLAlchemy/SQLite.
- today_provider explícito permanece disponível para os testes sintéticos
  existentes. Não deve ser fornecido pela composição da aplicação em produção.
  utc_now_provider permite testes com relógio controlado.

## Conduta operacional

Se houver StockClockError, não alterar timestamps, não excluir histórico e não
forçar a operação. Conferir a data/hora do computador e o fuso; se o histórico
contiver uma data futura indevida, encaminhar à administração responsável para
análise e procedimento de recuperação auditado. Não há correção automática.
Não avançar artificialmente o relógio para contornar a proteção.

## Escopo e limites

Não há alteração de esquema ou dependências. A comparação usa a ordenação
lexicográfica dos timestamps UTC canônicos armazenados pelo ORM. Não constitui
validação integral de dados SQL adulterados ou de representações não canônicas.
A consulta ao máximo pode exigir varredura do ledger; medir antes de distribuir,
e considerar índice em revisão futura se necessário. Não altera as 53 triggers.
Não detecta avanço indevido do relógio nem retrocessos que ainda sejam posteriores
à maior data registrada. Não é uma fonte de tempo confiável contra adulteração.
A política abrange novos eventos do ledger e sua auditoria, inclusive os ajustes
ou recebimentos registrados por serviços compostos; não sincroniza timestamps
próprios de inventários, solicitações, catálogo, usuários ou outros eventos.
Não modifica timestamps históricos, indicadores ou leituras durante retrocesso.
A política de inicialização/recuperação e a integridade temporal dos demais
registros devem ser avaliadas antes da homologação. Operações longas utilizam
seu instante de referência, não o instante do commit.

## Testes

Os testes específicos utilizam banco migrado até head. O teste existente de
indicadores com totais acima do limite SQLite teve apenas a ordem das entradas
reorganizada cronologicamente; valores, chaves e assertivas foram preservados.
