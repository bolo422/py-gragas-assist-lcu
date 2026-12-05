# Gragas Assist

Assistente local de League of Legends com interface web simples. Não requer Flask,
Node, pip, chave da API pública da Riot nem instalação de dependências.

## Como executar

1. Execute **`start.bat`** com um duplo clique. Requer Python 3.10+.
2. A página `http://127.0.0.1:8765` abrirá no navegador padrão.
3. Escolha até três campeões para pick e três para ban, na ordem desejada.
4. Ative as automações que quiser usar. Abra o cliente do LoL se ainda estiver fechado.

As três automações começam **desligadas na primeira execução**. Alterações são
salvas automaticamente em `data/settings.json` e restauradas ao reiniciar.
O assistente detecta e reconecta ao cliente automaticamente.

Para encerrar, clique em **Encerrar aplicativo** ou feche o terminal / pressione
Ctrl+C nele. Fechar somente a página do navegador não para o servidor local.

Também é possível executar `python app.py` ou `start.bat --no-browser`.
Se a porta estiver ocupada, use `start.bat --port 8766`.
O iniciador localiza instalações do Python do Windows, inclusive o gerenciador de
instalação usado pelo Python 3.14. Caso necessário, defina a variável de ambiente
`GRAGAS_PYTHON` com o caminho completo do interpretador.

## Atualizações do aplicativo

Desde a versão 1.1.0, o Gragas Assist consulta automaticamente a release estável
mais recente no [GitHub](https://github.com/bolo422/py-gragas-assist-lcu/releases).
A interface exibe a versão em execução e oferece **Atualizar para vX.Y.Z** somente
quando houver uma versão mais nova com um ZIP válido. Também é possível clicar em
**Verificar atualizações**. Sem internet, o restante do app continua funcionando.

Ao clicar em Atualizar, o programa baixa o ZIP oficial em memória, verifica seu
tamanho e o SHA-256 informado pelo GitHub, descompacta em uma pasta temporária e
substitui os arquivos do aplicativo. O ZIP baixado não fica salvo em disco.
Preferências, retratos, catálogo em cache e arquivos pessoais são preservados.
O SHA-256 verificado, a versão e a tag da release instalada ficam registrados em
`data/installed-release.json` (ou no diretório indicado por `--data-dir`). Uma
instalação manual sem esse registro mantém apenas a versão estática, sem inventar
um hash do pacote. A interface mostra o SHA-256 quando o registro corresponde à
versão em execução.

Aguarde a mensagem de conclusão antes de fechar o terminal. O app não se reinicia
sozinho: clique em **Encerrar aplicativo** e abra `start.bat` novamente. Em caso de
falha na substituição, os arquivos anteriores são restaurados. Se uma interrupção
brusca ou falha de restauração deixar a pasta `.gragas-update-lock`, não reinicie a
instalação incompleta: feche todas as instâncias, restaure os arquivos usando uma
release conhecida (em nova pasta, se necessário, preservando `data/`) ou os backups
em `.gragas-update-*/backup/`. Remova a trava somente depois da recuperação.

A versão 1.0.0 não contém o atualizador; quem ainda estiver nela precisa baixar e
extrair uma versão atualizada manualmente uma vez, mantendo seu diretório `data/`.

### Publicar uma nova release

1. Altere `APP_VERSION` em `updater.py` para a nova versão estável `X.Y.Z`.
2. Gere um ZIP chamado `GragasAssist-vX.Y.Z.zip`, com os arquivos de distribuição
   diretamente na raiz (sem pasta que os envolva). Em PowerShell, na raiz do repo:

   ```powershell
   @'
   from updater import APP_VERSION, PACKAGE_FILES
   from zipfile import ZipFile, ZIP_DEFLATED

   filename = f"GragasAssist-v{APP_VERSION}.zip"
   with ZipFile(filename, "w", ZIP_DEFLATED) as archive:
       for name in PACKAGE_FILES:
           archive.write(name, name)
   print(filename)
   '@ | python -
   ```

3. Publique uma release estável com a tag `vX.Y.Z` e anexe o ZIP como asset.
   O atualizador exige o digest `sha256:` de 64 caracteres hexadecimais informado
   pelo GitHub na API de releases para esse asset.

O ZIP deve incluir os arquivos base declarados em `PACKAGE_FILES`:
`start.bat`, `app.py`, `automation.py`, `lcu.py`, `portraits.py`, `index.html`,
`champions.json`, `README.md`, `LICENSE.txt` e `updater.py`. Mantenha a declaração
estática `APP_VERSION = "X.Y.Z"` em `updater.py`. Novos módulos do aplicativo
podem ter nomes `gragas_*.py` na raiz e devem ser adicionados a `PACKAGE_FILES`
na nova versão, para que possam ser substituídos em atualizações posteriores.
Módulos novos que conflitem com um arquivo local não serão instalados. Não inclua
`data/`, `.git/`, testes, arquivos pessoais, ZIPs ou pastas extras na distribuição.

## Comportamento

- **Aceite:** observa o ready check e aceita apenas quando está em andamento
  e o jogador ainda não respondeu. Evita enviar novamente um aceite bem-sucedido.
- **Pick:** na fase de declaração, mostra o campeão da primeira posição sem
  confirmar o pick. Quando chega o turno do jogador, tenta a primeira preferência
  permitida pelo cliente, respeitando bans e picks já realizados.
- **Ban:** no turno do jogador, usa a primeira preferência permitida pelo cliente.
  Ignora campeões já banidos/selecionados, intenções de aliados e, se o auto-pick
  estiver ligado, os próprios campeões escolhidos para pick.
  Se a lista de baníveis da LCU não indicar uma preferência livre, tenta selecionar
  uma opção segura sem confirmar, observa a seleção no cliente e só confirma após
  outra espera, rechecando as intenções dos aliados.
- Se nenhuma das três preferências estiver disponível, não escolhe um campeão
  aleatório. O jogador deverá escolher manualmente.
- Antes de cada aceite, pré-pick, pick, ban e nova tentativa, sorteia uma espera
  entre 3 e 5 segundos. O monitoramento continua durante a espera; se a ação
  não for mais válida ou a automação for desligada, a execução é cancelada.
  Com um turno mais curto que a espera, pode ser necessário agir manualmente.
- A automação não entra em filas, não cria lobbies e não faz ações durante a partida.
  Picks/bans funcionam nos modos que oferecem as ações normais de champion select
  no cliente. Modos sem esse fluxo (ex.: seleção aleatória) não são automatizados.

O catálogo inicial dos campeões do modo padrão vem de um snapshot consultado
em 05/12/2026 no [CommunityDragon](https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/pt_br/v1/champion-summary.json),
com 173 nomes e IDs. O programa tenta buscar a versão mais recente do
[Data Dragon oficial](https://developer.riotgames.com/docs/lol#data-dragon) ao
iniciar e quando você clica em Atualizar lista. A última lista válida é mantida
em cache; se a internet estiver indisponível, usa o cache ou o snapshot incluído.

As seis preferências exibem retratos quadrados dos campeões escolhidos. Os
retratos são obtidos sob demanda no Data Dragon, com fallback pelo CommunityDragon,
e ficam em `data/champion-icons/` para reutilização offline. A seleção continua
por nome; quando uma imagem não estiver disponível, as iniciais são exibidas.

## Organização

| Arquivo | Responsabilidade |
|---|---|
| `start.bat` | Localiza o Python e inicia tudo. |
| `app.py` | Servidor local, estado, catálogo, configuração e loop de conexão. |
| `lcu.py` | Descoberta de credenciais e cliente HTTPS local. |
| `automation.py` | Regras de aceite, hover, pick e ban. |
| `portraits.py` | Consulta e cache local dos retratos de campeão. |
| `updater.py` | Versão do app, consulta às releases, download e atualização segura. |
| `index.html` | Interface web, CSS e JavaScript, sem bibliotecas externas. |
| `champions.json` | Catálogo inicial para uso offline. |
| `tests/` | Testes de integração simulados e regras de automação. |
| `old_auto_accept.py` | Script original preservado, não utilizado pelo app. |

O servidor escuta somente em `127.0.0.1`. As operações que alteram configurações
exigem um token local da interface, e credenciais da LCU nunca são enviadas à
página ou armazenadas em disco. Como a LCU usa um certificado próprio, a
exceção de TLS é restrita à conexão local. É possível usar um certificado CA
da Riot definindo `LCU_CA_FILE` com o caminho do PEM.

## Testes

```powershell
python -m unittest discover -s tests -v
```

Os testes de automação utilizam uma API simulada, não entram em partidas reais.
O acesso ao cliente real depende do ambiente e da versão atual do jogo.

Documentação da integração: [LCU API](https://lcu.kebs.dev/),
[Riot Developer Portal](https://developer.riotgames.com/docs/lol).

## Aviso

A LCU não possui suporte oficial para aplicativos de terceiros e pode mudar
sem aviso. Consulte a [política de aplicativos de terceiros da Riot](https://support.riotgames.com/en-us/riot/events/third-party-applications).
Automatizar ações em nome do jogador pode violar as regras; use a seu critério.
Gragas Assist não é endossado pela Riot Games e não representa a Riot Games.
