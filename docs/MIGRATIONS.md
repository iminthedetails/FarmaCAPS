# Migrações — Fase 02E.1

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

Triggers de imutabilidade e de proteção de revisões (FC-004), vínculo referencial de operadores, autorização, normalização temporal de usuários (FC-011), backups/restauração e empacotamento Windows ainda pendentes. Não usar em produção antes da homologação. Dependências continuam com intervalos de versão, não lockfile (FC-006).
