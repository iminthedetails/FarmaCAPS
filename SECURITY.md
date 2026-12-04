# Segurança, ameaças e recuperação — proposta
Contas individuais Argon2id, sem senha padrão; provisionamento e redefinição autorizados, bloqueio por inatividade, limitação de tentativas, verificação de perfil nos casos de uso. Coordenadora aprova ajustes, estornos e reposição; técnica registra operações e contagens; psiquiatra consulta; admin técnico mantém instalação e recuperação. Validar matriz antes da implementação.

| Ameaça | Mitigação proposta | Limitação |
|---|---|---|
| Acesso a sessão compartilhada | Login individual e bloqueio automático | Contas Windows compartilhadas enfraquecem isolamento |
| Manipulação do SQLite | NTFS, menor privilégio, trilha de eventos e conciliação | Administrador local pode adulterar arquivos |
| Falha de disco | Backup consistente e cópia em local institucional separado | Backup no mesmo HDD não protege de falha física |
| Perda de energia | Transações duráveis, teste de encerramento abrupto | Testar no ambiente alvo |
| Instalação maliciosa | Artefatos versionados, hash verificado, assinatura a avaliar | Hash exige canal confiável |
| Dados pessoais em campos livres | Minimização, avisos e auditoria sem segredos | Treinamento e revisão ainda necessários |

## Backup e recuperação
Proposta: backup diário e antes de migração/atualização, retenção 30 dias, verificação com mecanismo de backup consistente do SQLite, cópia em destino separado autorizado. Não copiar banco ativo isoladamente de seu journal/WAL. Proteger backups e chaves conforme política institucional. Testar restauração em arquivo isolado; validar integridade, esquema e conciliação de saldos antes de substituir banco; preservar original e registrar restauração. RPO 24h/RTO 4h são alvos condicionados a validação, não garantias. Falha de backup gera alerta. Computador desligado não executa tarefas. Criptografia de disco/banco e política NTFS dependem do Windows e gestão local. Sem criptografia artesanal.

Não inserir pacientes ou receitas em campos livres. Autorização institucional, validação de fluxo de controlados e política de retenção de registros são pré-condições para produção.
