# Plano de testes — critérios de aceitação propostos
Nenhum teste de aplicativo executado ainda. Fixtures exclusivamente fictícias. Testar regras unitárias, persistência SQLite real em arquivo, interface e instalador Windows em fases próprias.

| Área | Casos mínimos |
|---|---|
| Fundação | Importar pacote; pytest básico; lint e tipos conforme configuração autorizada |
| Estoque | Entrada/saída, negativo, PVPS e lote real, múltiplos lotes, repetição idempotente, rollback e corrida de conexões |
| Validade | Limites de datas, vencido bloqueado para consumo mas descarte permitido, validade obrigatória ausente, abertura e quarentena |
| Histórico | Estorno único, ajuste aprovado, inventário concorrente, auditoria transacional |
| Reposição | Parcial/integral, cancelamento residual, duplicação, pendências na sugestão |
| Segurança | Login, hash, perfil insuficiente, bloqueio de sessão, ausência de segredos em logs, acesso direto ao arquivo como risco residual |
| Importação | Dados inválidos/ausentes, prévia, duplicidade, sem invenção de saldos |
| Recuperação | Backup ativo consistente, restauração isolada, corrupção, disco cheio, atualização e migração interrompida |
| UI | Pesquisa, teclado, alertas legíveis, erro compreensível, sem congelamento em operações demoradas |
| Distribuição | Instalação, atualização, preservação do banco, operação sem privilégios administrativos, ambiente offline |

Cada etapa seleciona somente testes pertinentes. Relatar falhas e testes não executados, sem inventar resultados. Homologação com operadoras e inventário inicial antes do uso real. Metas propostas no SRS precisam ser medidas no hardware alvo.
