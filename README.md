# FarmaCAPS Desktop

Sistema local de gestão de estoque de medicamentos e insumos para posto de enfermagem de CAPS AD. Desenvolvido para Windows, em português, com operação offline e sem cadastro de pacientes.

**Estado:** em desenvolvimento — núcleo transacional implementado (checkpoint 02C.4). Ainda não há interface gráfica, instalador ou versão autorizada para produção.

## Objetivos

- Controlar entradas, saídas e lotes com rastreabilidade.
- Prevenir perdas por vencimento e desabastecimento.
- Facilitar inventário e solicitações de reposição, sem substituir os registros oficiais.

## Estado da implementação

| Componente | Estado |
|---|---|
| Python, SQLAlchemy e SQLite | Implementado |
| Produtos, lotes, conversões | Modelos implementados |
| Ledger, saldo, idempotência e estornos | Serviço implementado |
| Controle de validade no consumo | Implementado no serviço |
| FEFO automático, alertas, inventário e reposição | Planejado |
| Autenticação, auditoria e backups | Planejado |
| PySide6, instalador Windows | Planejado |

Referência de validação: 114 testes aprovados no checkpoint 02C.4 conforme relatório do executor e auditoria diferencial anterior; ambiente Windows ainda não homologado. Consulte `docs/ROADMAP.md` e `docs/DATABASE.md`.

## Ambiente de desenvolvimento

Requer Python 3.12 ou superior. Em um clone do repositório, crie um ambiente virtual e instale o projeto com dependências de desenvolvimento declaradas em `pyproject.toml`.

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check src tests
.\.venv\Scripts\python.exe -m mypy src/farmacaps
```

Linux:

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check src tests
.venv/bin/python -m mypy src/farmacaps
```

Esses comandos são para desenvolvimento/testes, não para instalação institucional. As dependências ainda não estão totalmente fixadas (FC-006).

## Organização

```text
src/farmacaps/
  domain/          # domínio (estrutura inicial)
  application/     # serviço transacional de estoque
  infrastructure/  # engine SQLite e modelos ORM
  presentation/    # interface futura
tests/             # testes unitários e de integração
docs/              # requisitos, arquitetura, segurança e roadmap
prompts/           # tarefas delimitadas
```

## Documentação

- [Contexto permanente](PROJECT_CONTEXT.md)
- [Arquitetura](docs/ARCHITECTURE.md)
- [Modelo de dados](docs/DATABASE.md)
- [Regras de negócio](docs/BUSINESS_RULES.md)
- [Plano de testes](docs/TEST_PLAN.md)
- [Segurança](docs/SECURITY.md)
- [Roadmap](docs/ROADMAP.md)
- [Instruções para agentes](AGENTS.md)

## Segurança e colaboração

Não incluir planilhas institucionais, bancos de dados operacionais, credenciais, backups, ambientes virtuais ou dados de pacientes no repositório. Usar dados fictícios em testes. A autorização de uso real depende de validação institucional, segurança, recuperação e testes no Windows. O software não é prontuário, não prescreve e não substitui os controles oficiais.

Agentes devem respeitar `AGENTS.md` e executar apenas tarefas expressamente autorizadas. Commits e pushes dependem de autorização; não avançar fases automaticamente.
gurança. Não há testes de aplicativo executados ainda.
