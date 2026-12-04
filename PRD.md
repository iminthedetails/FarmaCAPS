# PRD — Requisitos do produto
**Versão:** 0.1 · proposta para revisão

## Problema e objetivo
O estoque de medicamentos, pomadas, materiais e testes rápidos é acompanhado por planilha de validade. A unidade não tem padronização quantitativa de estoque e solicita reposição conforme necessidade. O software deve produzir saldo rastreável, prevenir vencimento e falta e reduzir esforço administrativo.

## Usuários e ambiente
- Coordenadora enfermeira: responsável operacional, parâmetros, ajustes, reposição e relatórios.
- Técnica de enfermagem: entradas, saídas e contagem física, conforme autorização.
- Psiquiatra: acesso opcional exclusivamente consultivo.
- Administrador técnico designado pela instituição: manutenção, sem rotina de movimentação; não implica direito de acesso irrestrito aos arquivos.
- Um PC Windows no posto, i3-13100, 8 GB de RAM, HDD 500 GB. Versão do Windows, permissões e destino de backup a confirmar.

## Escopo do MVP
Cadastro de produtos e unidades; lotes e validades; entradas e saídas; abertura de embalagens quando aplicável; inventário e estornos; alertas; lista e acompanhamento de reposição; dashboard e relatórios; contas, auditoria e backup/restauração; importador Excel assistido; instalador Windows offline.

## Fora do escopo
Pacientes, receitas, dados clínicos, administração ou dispensação individual, prescrição, cálculo de doses, envio automático de solicitação, integração com sistema online, telemetria, IA em runtime, multiunidade e acesso remoto. A solicitação oficial permanece a cargo da coordenadora. Se dispensação domiciliar usar o mesmo estoque físico, registrar baixa agregada por lote sem identificação; se separado, excluir esse estoque do sistema.

## Sucesso e métricas
| Métrica | Definição inicial |
|---|---|
| Perda por vencimento | Quantidade descartada por produto/unidade; não somar comprimidos e frascos como volume equivalente |
| Falta | Produto ativo controlado com saldo disponível zero; duração a partir das observações registradas |
| Divergência | Saldo físico menos saldo digital no inventário, por produto/lote |
| Cobertura | Saldo disponível / consumo médio diário registrado, quando confiável |
| Reposição | Tempo entre encaminhamento registrado e recebimento; itens pendentes |
| Qualidade cadastral | Lotes sujeitos a validade sem data ou produtos sem parâmetros |

Registrar linha de base após inventário inicial. Não prometer redução percentual antes de medir. Metas propostas de UX: operação usual de saída em até 15 segundos após login; alertas relevantes em tela inicial; avaliar com as duas operadoras. Metas de desempenho em hardware alvo são hipóteses, não benchmarks medidos.
