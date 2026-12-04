[PROJECT_CONTEXT.md](https://github.com/user-attachments/files/35842383/PROJECT_CONTEXT.md)
# FarmaCAPS — contexto permanente
Revisão 0.3 — checkpoint 02C.4. Especificação, não autorização de execução.

## Finalidade e ambiente
Software institucional complementar de gestão de estoque de medicamentos e insumos do posto de enfermagem de um CAPS AD, para reduzir perdas por vencimento e desabastecimento. Desktop Windows nativo, offline, um computador i3-13100, 8 GB RAM, HDD 500 GB. Versão do Windows a confirmar. Português brasileiro. Sem serviços externos, IA em produção, telemetria ou acesso remoto.

O controle atual é uma planilha Excel de validades, com 58 registros em quatro categorias (medicações, pomadas, materiais e testes rápidos), sem colunas próprias para quantidade e lote. Importação assistida, seguida de inventário físico; nunca inventar saldos. A reposição é solicitada pela coordenadora à farmácia central, conforme necessidade, com receitas específicas quando aplicável. O aplicativo apenas auxilia a lista de necessidades e acompanha recebimentos, sem guardar receitas nem substituir procedimento oficial.

## Usuários
Duas operadoras principais: coordenadora enfermeira e técnica de enfermagem. Psiquiatra opcional, apenas consulta. Administrador técnico designado, separado da operação. Quatro perfis possíveis não significam quatro usuários operacionais. Permissões propostas dependem de homologação.

## Escopo
Produtos, categorias, unidades e conversões; lotes, validade e embalagens abertas; entradas, saídas, estornos e inventário; alertas; reposição parcial/integral; dashboard, relatórios e Excel; autenticação, auditoria, backups e instalador. Sem cadastro de pacientes, prescrições, registros clínicos ou dispensação individual. Saídas domiciliares agregadas por lote somente se retiradas do estoque físico controlado; confirmar separação física. Nenhum dado real no repositório ou nos agentes.

## Tecnologia e arquitetura
Python, PySide6/Qt Widgets, SQLite, SQLAlchemy, Alembic. Monólito modular: domain, application, infrastructure, presentation. Dependências auxiliares propostas: openpyxl, PyQtGraph, Argon2id, pytest/pytest-qt, Ruff, mypy, PyInstaller, Inno Setup. Pydantic apenas se necessário. Versões e licenças a validar na etapa pertinente. Sem servidor, Docker em produção, Firebase ou PostgreSQL. Regras de negócio fora da UI; persistência isolada. Ledger de movimentações como fonte de verdade, saldo físico derivado do histórico sem materialização; proibir negativo, duplicação e histórico editável. PVPS com confirmação física do lote. Validade obrigatória desconhecida bloqueia consumo; vencimento não baixa automaticamente o estoque. Unidades inteiras, conversões rastreáveis. Estoque físico, disponível, reserva, aberto e quarentena distintos.

## Engenharia e segurança
Priorizar confiabilidade, segurança obrigatória, usabilidade e manutenção. Contas individuais, Argon2id, autorização em casos de uso, sessões bloqueadas por inatividade, auditoria e proteção de arquivos Windows. Acesso direto ao SQLite por administrador local é risco residual; não alegar inviolabilidade. Backup consistente diário e antes de atualização/migração, cópia separada do HDD, retenção inicial proposta 30 dias, restauração testada. Dados fora da pasta de instalação. Não usar dados de pacientes nem dados reais em testes. Homologação e autorização institucional antes de produção. O software não substitui escrituração obrigatória nem decide condutas clínicas.

## Estado do código
Cinco tabelas ORM e serviço transacional de estoque implementados; 114 testes aprovados conforme a validação reportada e a auditoria diferencial anterior. As funcionalidades restantes continuam planejadas. Ver docs/DATABASE.md para o esquema real e ROADMAP.md para o progresso.

## Documentos e decisões
PRD, SRS, BUSINESS_RULES e DATABASE detalham os requisitos; ARCHITECTURE, SECURITY, IMPORT_EXCEL, TEST_PLAN e ROADMAP complementam. Pendências: Windows e permissões, destino de backup, protocolos de produtos controlados e abertos, unidades, limiares, separação dos estoques e aprovação institucional. Sem ML no MVP; indicadores descritivos e estimativas somente com histórico confiável. Preferir desenvolvimento incremental, testes de invariantes e revisão independente para mudanças críticas.

Este documento descreve o produto. AGENTS.md define limites permanentes. Somente uma instrução explícita do usuário autoriza executar a tarefa atual. ROADMAP.md é informativo e não autoriza etapas futuras.
