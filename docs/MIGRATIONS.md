# Migrações — Fase 02E.2

A revisão `0001_initial_schema` congela o esquema das 12 tabelas de aplicação do checkpoint 02D.5. O Alembic cria também `alembic_version`. O arquivo de revisão contém DDL explícito e não importa os modelos atuais; revisões futuras devem acrescentar novas migrações, não reescrever esta.

## Ambiente de desenvolvimento

A partir da raiz do repositório, com Python 3.12+ e ambiente virtual ativo:

```sh
python -m pip install -e ".[dev]"
python -m alembic -x "db_path=./farmacaps_dev.sqlite3" upgrade head
python -m alembic -x "db_path=./farmacaps_dev.sqlite3" current
python -m alembic -x "db_path=./farmacaps_dev.sqlite3" check
python -m pytest -q
```

O caminho deve ser informado explicitamente e seu diretório pai deve existir. Não usar arquivos institucionais, planilhas ou bancos de produção para ensaios. No Windows, mantenha aspas ao redor do argumento inteiro quando houver espaços no caminho. O arquivo é criado se não existir. `current` e `check` não substituem verificações de integridade e backups.

## Política de segurança inicial

- Suporta banco novo/vazio. Banco não vazio sem revisão Alembic registrada é recusado, inclusive quando a tabela de versão existe mas está vazia. Não usar `stamp` para contornar esta proteção. Um banco antigo requer procedimento de migração e backup explicitamente aprovado.
- A execução reutiliza `create_database_engine` (FK ON, busy_timeout, controle explícito de transação). `BEGIN IMMEDIATE` e DDL transacional mantêm o esquema e o registro de versão na mesma transação. Falhas devem deixar o banco sem alterações parciais; o arquivo vazio pode permanecer no disco.
- A revisão inicial recusa downgrade destrutivo. Recuperação futura será feita por backup verificado ou migração corretiva. Não executar downgrade em banco de uso real.
- Não há suporte a `--sql` nesta fase. Não há inicialização automática na futura aplicação desktop ainda.
- `Base.metadata.create_all` permanece apenas nos testes existentes. Não usá-lo para atualizar um banco versionado.
- Não cria usuários, credenciais, dados de pacientes ou registros iniciais.

## Validação

O novo `test_migrations.py` testa esquema refletido (incluindo CHECK, FK, UNIQUE, índices e predicados parciais) contra uma base de referência construída pelos modelos, ausência de drift pelo Alembic, criação e reexecução, rollback de DDL, recusa de banco não versionado, proteção contra downgrade e constraints efetivas. A comparação é uma garantia de paridade do esquema atual, não uma auditoria completa de dados.

## Próximas etapas

Vínculo referencial de operadores, autorização, normalização temporal de usuários (FC-011), backups/restauração e empacotamento Windows ainda pendentes. Não usar em produção antes da homologação. Dependências continuam com intervalos de versão, não lockfile (FC-006).


## Revisão 0002_history_guards

A segunda revisão acrescenta triggers SQLite sem reescrever a revisão inicial, alterar as tabelas ou importar os modelos atuais. Aplicar `upgrade head` em banco vazio ou em banco de desenvolvimento íntegro na revisão 0001. Antes de atualizar banco operacional, exigir backup verificável e validação de integridade dos dados; a revisão não faz saneamento retrospectivo. O downgrade das proteções é recusado.

Proteções:

- Ledger e eventos de auditoria são append-only: UPDATE, DELETE e inserções conflitantes que poderiam substituir registros existentes são recusados. Após o evento de auditoria, novos itens não podem ser anexados à movimentação. A inserção do evento verifica ator, timestamp textual persistido, tipo e existência de itens.
- Produtos e lotes não podem ser excluídos nem substituídos. A unidade básica fica imutável com qualquer histórico ou conversão cadastrada; associação do lote fica imutável com histórico. Antes disso, a mudança exige incremento exato da revisão. Atualizações operacionais continuam permitidas sem alterar a revisão. Os demais campos de identidade ficam congelados até política de correção auditada. Conversões não podem ser excluídas ou ter seu fator, identidade ou associação alterados.
- Inventários encerrados não podem ser editados; snapshots de abertura e linhas não podem ser apagados ou substituídos. Solicitações de reposição preservam linhas, recebimentos, identidade de abertura e transições já realizadas. A associação de um recebimento verifica o tipo de movimento, o produto, as revisões, a existência de auditoria e a condição de não estornado no momento do vínculo.
- A colisão com chaves existentes é bloqueada antes de INSERT, inclusive quando o comando usa OR REPLACE; a proteção não depende de recursive_triggers. Isso também recusa INSERT OR IGNORE/UPSERT conflitante nas tabelas protegidas: a aplicação utiliza idempotência explícita, não esses atalhos.

Limites: estas são barreiras de integridade, não controle de acesso nem proteção criptográfica. Um operador com acesso arbitrário ao arquivo pode remover triggers, alterar o esquema, desativar FKs na própria conexão ou fabricar novos registros. Em particular, o banco ainda permite a inserção direta de uma movimentação incompleta sem evento, alterações diretas de contagem em inventários abertos sem o incremento coordenado da revisão, inclusão direta de linhas em inventário aberto sem contagem ou solicitação em rascunho, e não recalcula todas as regras de saldo/pendência/estorno em SQL. Essas regras continuam no serviço transacional. Não usar acesso SQL direto para operação rotineira. Não há integração de identidade autenticada dos operadores, nem auditoria administrativa, nem garantia de saneamento de históricos anteriores. Antes da entrega, a aplicação deverá inicializar/verificar a revisão do banco e proteger o arquivo local.

Os testes da revisão 0001 continuam direcionados explicitamente à revisão inicial; `alembic check` é executado sobre o head em `test_history_guards.py`. Testes antigos que simulam corrupção continuam usando create_all de propósito. Os novos testes usam o banco efetivamente migrado e verificam DDL transacional, upgrade, preservação de dados, reexecução, rejeição das mutações e fluxos legítimos de estoque, inventário e reposição. O `alembic check` não compara triggers: sua existência e comportamento são verificados pelos testes específicos.

## Revisão 0003_account_foundation

Adiciona duas tabelas de segurança e nove triggers (62 no total), sem modificar as revisões anteriores. Recusa atualização quando `users` contém registros anteriores à autenticação; não inventa contas nem vincula atores históricos. Bancos com histórico operacional sem usuários podem ser migrados, mas não podem receber o bootstrap de instalação nova. Não executar downgrade. Ver `ACCOUNT_BOOTSTRAP.md` para o contrato e os limites. A comparação completa do esquema refletido e das definições das 53 triggers antigas é testada no novo head.

## Revisão 0004_login_foundation

Acrescenta `login_limits` e `login_events`, com FK para contas e três triggers append-only para eventos (65 triggers no total). Preserva as 62 definições anteriores e contas já provisionadas na 0003. Não cria conta, sessão ou credencial padrão. O bootstrap passa a exigir a revisão 0004 e banco de aplicação vazio. Downgrade recusado. Ver `AUTHENTICATION.md` para política de janela, limitação e fronteira de confiança.

## Revisão 0005_account_administration

Acrescenta `account_events` com três triggers append-only (68 no total), sem alterar tabelas existentes ou revisões anteriores. Bootstrap exige 0005 e ausência de registros em todas as 17 tabelas de aplicação. Contas já provisionadas e eventos anteriores são preservados; não há criação automática de contas. Downgrade recusado. Ver `ACCOUNT_ADMINISTRATION.md`. A paridade do esquema e a preservação de triggers devem ser verificadas no head; `alembic check` isoladamente não verifica triggers.
