# AGENTS — limites permanentes
O contexto descreve o produto, não autoriza sua implementação. Somente a tarefa explícita do usuário, delimitada no prompt atual, autoriza ações. CURRENT_TASK.md é um registro informativo, não um disparador automático.

## Economia de cota e escopo
- Leia apenas os arquivos expressamente indicados para a tarefa; não escaneie recursivamente o repositório nem releia toda a documentação a cada turno.
- Não avance fases, refatore preventivamente, crie arquivos extras ou instale dependências sem autorização. Não faça buscas externas, subagentes, Orchestrator, paralelismo ou auditoria ampla por iniciativa própria.
- Não execute comandos destrutivos, não altere credenciais, não faça commit/push/publicação sem autorização. Preserve arquivos existentes e mudanças do usuário.
- Se uma ação indispensável estiver fora do escopo, pare e descreva o bloqueio. Não expanda o trabalho. No máximo duas tentativas de correção por problema, respeitando o limite da tarefa.
- No fim, informe arquivos alterados, testes reais ou não executados, impedimentos e próxima ação sugerida. Pare. Não faça a próxima ação.
- Limites de prompt não são um teto técnico de tokens; mantenha análise e relatório proporcionais.

## Invariantes para quando houver autorização de código
- Python tipado, domínio independente de Qt/SQLAlchemy/Windows, UI sem acesso direto ao banco, permissões nos casos de uso.
- Quantidades inteiras; movimentos imutáveis pela aplicação, estornos compensatórios, operações atômicas/idempotentes; SQLite com FK habilitadas por conexão. Nunca burlar invariantes para passar testes.
- Não inventar testes executados. Testar em SQLite real em arquivo, incluindo concorrência quando pertinente; datas civis e relógio injetável. Não alterar testes para esconder falhas.
- Sem pacientes, receitas, prontuários, IA em runtime, telemetria, nuvem ou dados reais em fixtures. Não criar acesso técnico oculto, senhas padrão ou logs de segredos.
- Dependências mínimas, versões e licenças verificadas na fase correspondente. Não alegar conformidade legal ou auditoria inviolável.
- Se a plataforma não carregar AGENTS.md automaticamente, a instrução expressa do usuário para ler este arquivo continua necessária.
