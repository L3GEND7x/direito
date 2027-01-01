#!/usr/bin/env python3
"""
tvstick.py - diagnostico e ajustes leves para TV Stick Android, via ADB pelo Wi-Fi.

Uso (troque o IP pelo do seu Stick):
  python tvstick.py 192.168.0.50 diagnostico
  python tvstick.py 192.168.0.50 usb
  python tvstick.py 192.168.0.50 monitorar --minutos 60
  python tvstick.py 192.168.0.50 melhorar
  python tvstick.py 192.168.0.50 apps
  python tvstick.py 192.168.0.50 desativar nome.do.pacote
  python tvstick.py 192.168.0.50 desfazer

Precisa de Python 3.8+ e do ADB (Android platform-tools).
NAO instala firmware, NAO faz root, NAO apaga aplicativos e NAO mexe em
aplicativos de sistema. Script nenhum corrige falta de energia: para isso,
use carregador de tomada de 5 V.
"""
import argparse
import csv
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

PASTA = Path("tvstick_dados")
NOME_PACOTE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+")
# Numeros de serie genericos que varios Sticks baratos repetem.
SERIES_FALSOS = {"", "unknown", "null", "0123456789abcdef", "0000000000000000"}

# (grupo, chave, valor novo, explicacao)
AJUSTES = [
    ("global", "window_animation_scale", "0.5", "animacoes de janela mais rapidas"),
    ("global", "transition_animation_scale", "0.5", "transicoes mais rapidas"),
    ("global", "animator_duration_scale", "0.5", "efeitos mais rapidos"),
    ("global", "wifi_scan_always_enabled", "0", "menos busca de Wi-Fi em segundo plano"),
    ("global", "ble_scan_always_enabled", "0", "menos busca de Bluetooth em segundo plano"),
]


class ErroADB(Exception):
    pass


# ---------------------------------------------------------------- ADB basico

def iniciar_servidor():
    """Sobe o servidor do ADB sem ligar pipes a ele: com pipes, no Windows,
    o primeiro comando pode ficar preso esperando o servidor terminar."""
    try:
        subprocess.run(["adb", "start-server"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as e:
        raise ErroADB(f"nao consegui iniciar o servidor do ADB ({e})") from None


def adb(*args, tempo=20):
    try:
        # stdin=DEVNULL: sem isso o "adb shell" pode engolir o que voce digita nas perguntas.
        r = subprocess.run(["adb", *args], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=tempo)
    except subprocess.TimeoutExpired:
        raise ErroADB("o aparelho nao respondeu a tempo") from None
    except OSError as e:
        raise ErroADB(f"nao consegui executar o ADB ({e})") from None
    saida = (r.stdout or "").replace("\r", "").strip()
    if r.returncode != 0:
        erro = (r.stderr or "").replace("\r", "").strip()
        raise ErroADB(erro or saida or "falha no ADB")
    return saida


def shell(alvo, comando, tempo=20):
    return adb("-s", alvo, "shell", comando, tempo=tempo)


def tenta(alvo, comando, tempo=20):
    """Para leituras opcionais, que nem todo aparelho oferece."""
    try:
        return shell(alvo, comando, tempo) or "(sem informacao)"
    except ErroADB:
        return "(nao disponivel neste aparelho)"


def estado(alvo):
    try:
        return adb("-s", alvo, "get-state", tempo=10)
    except ErroADB as e:
        texto = str(e).lower()
        for nome in ("unauthorized", "offline", "authorizing", "connecting"):
            if nome in texto:
                return nome
        return "ausente"


def conectar(alvo, refazer=False, espera=60):
    """Conecta e espera o aparelho ficar pronto. 'espera' = segundos aguardando
    o usuario autorizar o computador na TV."""
    if refazer:  # limpa conexao antiga marcada como 'offline'
        try:
            adb("disconnect", alvo, tempo=10)
        except ErroADB:
            pass
    try:
        resposta = adb("connect", alvo, tempo=20)
    except ErroADB as e:
        resposta = str(e)
    limite = time.monotonic() + max(espera, 3)
    avisou = False
    while True:
        atual = estado(alvo)
        if atual == "device":
            return
        if atual == "unauthorized" and espera and not avisou:
            print("Aceite o aviso de depuracao na TV (marque 'Sempre permitir')...")
            avisou = True
        if atual == "ausente" or time.monotonic() > limite:
            break
        time.sleep(2)
    if atual == "unauthorized":
        raise ErroADB("o computador nao foi autorizado. Aceite o aviso na TV e rode de novo")
    raise ErroADB(f"nao consegui conectar em {alvo} (estado: {atual}). Confira o IP, se o PC e a TV "
                  f"estao no mesmo Wi-Fi e se a depuracao esta ligada. Resposta do ADB: {resposta}")


# ---------------------------------------------------------------- leituras

def ligado_ha(alvo):
    """Segundos desde que o aparelho ligou."""
    saida = shell(alvo, "cat /proc/uptime", 10)
    try:
        return float(saida.split()[0])
    except (IndexError, ValueError):
        raise ErroADB(f"resposta inesperada ao ler o tempo ligado: {saida[:80]!r}") from None


def memoria_livre(alvo):
    m = re.search(r"MemAvailable:\s+(\d+)", tenta(alvo, "cat /proc/meminfo", 10))
    return int(m.group(1)) // 1024 if m else None


def temperatura(alvo):
    """Maior temperatura plausivel (graus C) entre os sensores legiveis.
    Os sensores usam milesimos (45000), decimos (450) ou graus (45)."""
    valores = []
    saida = tenta(alvo, "cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null; true", 10)
    for t in re.findall(r"^\s*(-?\d+)\s*$", saida, re.M):
        n = int(t)
        candidatos = (n / 1000,) if abs(n) >= 1000 else (float(n), n / 10)
        for c in candidatos:
            if 10 <= c <= 130:
                valores.append(c)
                break
    return max(valores) if valores else None


def motivo_reinicio(alvo):
    props = ["sys.boot.reason", "ro.boot.bootreason", "persist.sys.boot.reason.history"]
    return "\n".join(f"  {p}: {tenta(alvo, 'getprop ' + p)}" for p in props)


def instalados(alvo, desativados=False):
    """Somente aplicativos instalados pelo usuario, nunca os de sistema."""
    cmd = "pm list packages -3" + (" -d" if desativados else "")
    return sorted(l[8:].strip() for l in shell(alvo, cmd, 30).splitlines() if l.startswith("package:"))


def protegidos(alvo):
    """Tela inicial e teclados: desativar qualquer um deles pode deixar a TV inutilizavel."""
    nomes = set()
    teclados = tenta(alvo, "settings get secure default_input_method") + ":" + \
        tenta(alvo, "settings get secure enabled_input_methods")
    for item in teclados.split(":"):
        if "/" in item:
            nomes.add(item.split("/")[0].strip())
    inicio = tenta(alvo, "cmd package resolve-activity --brief "
                         "-a android.intent.action.MAIN -c android.intent.category.HOME")
    for linha in inicio.splitlines():
        if "/" in linha and "=" not in linha:
            nomes.add(linha.strip().split("/")[0])
    return nomes


# ---------------------------------------------------------------- arquivos

def confirma(pergunta):
    try:
        return input(f"{pergunta} [s/N] ").strip().lower() in ("s", "sim")
    except EOFError:
        return False


def carimbo():
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def limpo(texto):
    return re.sub(r"[^0-9A-Za-z.-]", "_", texto)


def identidade(alvo):
    """Identifica o aparelho pelo numero de serie (o IP pode mudar depois de reiniciar)."""
    for cmd in ("getprop ro.serialno", "getprop ro.boot.serialno", "settings get secure android_id"):
        v = tenta(alvo, cmd).strip()
        if v.lower() not in SERIES_FALSOS and re.fullmatch(r"[0-9A-Za-z._-]{4,64}", v):
            return v
    return alvo


def arquivo_backup(alvo):
    arq = PASTA / f"backup-{limpo(identidade(alvo))}.json"
    antigo = PASTA / f"backup-{limpo(alvo)}.json"  # formato da versao anterior (por IP)
    if not arq.exists() and antigo.exists() and antigo != arq:
        antigo.replace(arq)
    return arq


def ler_backup(arq):
    dados = {}
    if arq.exists():
        try:
            dados = json.loads(arq.read_text(encoding="utf-8"))
        except (ValueError, OSError) as e:
            raise ErroADB(f"o backup {arq} esta danificado ({e}). Nao vou sobrescreve-lo; "
                          "confira o arquivo antes de continuar") from None
    if not isinstance(dados, dict):
        raise ErroADB(f"o backup {arq} tem formato inesperado")
    if not isinstance(dados.get("ajustes"), dict):
        dados["ajustes"] = {}
    if not isinstance(dados.get("apps"), list):
        dados["apps"] = []
    return dados


def salvar_backup(arq, dados):
    temporario = arq.with_suffix(".tmp")
    temporario.write_text(json.dumps(dados, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporario, arq)  # troca atomica: nunca deixa backup pela metade


# ---------------------------------------------------------------- acoes

def diagnostico(alvo, _):
    seg = ligado_ha(alvo)
    mem, temp = memoria_livre(alvo), temperatura(alvo)
    partes = [
        ("APARELHO", "\n".join(f"  {n}: {tenta(alvo, 'getprop ' + p)}" for n, p in [
            ("Marca", "ro.product.manufacturer"), ("Modelo", "ro.product.model"),
            ("Placa", "ro.board.platform"), ("Android", "ro.build.version.release"),
            ("Correcao de seguranca", "ro.build.version.security_patch"),
            ("Tipo", "ro.build.characteristics")])),
        ("LIGADO HA", f"  {seg / 60:.1f} minutos"),
        ("MOTIVO DO ULTIMO REINICIO", motivo_reinicio(alvo)),
        ("MEMORIA DISPONIVEL", f"  {mem} MB" if mem is not None else "  (nao disponivel)"),
        ("TEMPERATURA MAXIMA", f"  {temp:.0f} C" if temp is not None else "  (sensor nao acessivel)"),
        ("ARMAZENAMENTO", tenta(alvo, "df -h /data")),
        ("PROCESSOS MAIS PESADOS", tenta(alvo, "top -b -n 1 -m 12", 30)),
        ("FALHAS REGISTRADAS", tenta(alvo, "dumpsys dropbox | tail -n 40", 30)),
        ("ERROS DE APLICATIVOS", tenta(alvo, "logcat -b crash -d -t 100", 30)),
    ]
    texto = "\n\n".join(f"== {t} ==\n{c}" for t, c in partes)
    arq = PASTA / f"diagnostico-{carimbo()}.txt"
    arq.write_text(texto, encoding="utf-8")
    print(texto)
    print(f"\nRelatorio salvo em: {arq.resolve()}")


# Classe USB -> o que costuma ser, em linguagem simples.
CLASSES_USB = {
    "01": "audio", "02": "comunicacao/rede", "03": "controle, teclado, mouse ou receptor",
    "06": "camera/imagem", "07": "impressora", "08": "armazenamento (pendrive/HD)",
    "09": "hub", "0a": "comunicacao/dados", "0e": "camera de video",
    "e0": "sem fio (Bluetooth)", "ef": "varias funcoes", "ff": "especifico do fabricante (muitas vezes o Wi-Fi interno)",
}

LER_USB = ('for d in /sys/bus/usb/devices/*; do [ -f "$d/idVendor" ] || continue; '
           'echo "@@${d##*/}"; for f in manufacturer product idVendor idProduct speed bMaxPower bDeviceClass; do '
           '[ -r "$d/$f" ] && echo "$f=$(cat "$d/$f" 2>/dev/null)"; done; '
           'echo "iface=$(cat "$d"/*:1.0/bInterfaceClass 2>/dev/null | head -n 1)"; done; true')
LER_ENERGIA = ('for p in /sys/class/power_supply/*; do [ -d "$p" ] || continue; echo "@@${p##*/}"; '
               'for f in type online present status health voltage_now voltage_max current_now current_max; do '
               '[ -r "$p/$f" ] && echo "$f=$(cat "$p/$f" 2>/dev/null)"; done; done; true')
LER_KERNEL = ("(dmesg 2>/dev/null || logcat -d -b kernel 2>/dev/null) | "
              "grep -iE 'under-?volt|brown-?out|low.?volt|vbus|over-?current|usb [0-9.-]+: (new |usb disconnect)' "
              "| tail -n 40; true")


def blocos(saida):
    """Converte '@@nome' + linhas 'chave=valor' em {nome: {chave: valor}}."""
    itens, atual = {}, None
    for linha in saida.splitlines():
        linha = linha.strip()
        if linha.startswith("@@"):
            atual = itens.setdefault(linha[2:], {})
        elif atual is not None and "=" in linha:
            chave, _, valor = linha.partition("=")
            atual[chave.strip()] = valor.strip()
    return itens


def em_unidade(valor, unidade):
    """O kernel informa microvolts/microamperes. Devolve '5.02 V' ou '' se nao der."""
    try:
        n = int(valor)
    except (TypeError, ValueError):
        return ""
    return f"{n / 1_000_000:.2f} {unidade}" if abs(n) >= 1000 else f"{n} {unidade}?"


def usb(alvo, _):
    linhas, alertas = [], []

    # 1. Dispositivos ligados ao barramento USB do Stick
    dispositivos = blocos(tenta(alvo, LER_USB, 20))
    externos = {n: d for n, d in dispositivos.items() if d.get("idVendor", "").lower() != "1d6b"}
    linhas.append("== DISPOSITIVOS USB NO STICK ==")
    if not dispositivos:
        linhas.append("  (o aparelho nao deixa ler a lista de USB)")
    elif not externos:
        linhas.append("  Nenhum dispositivo, so as portas (hubs internos).")
    for nome, d in sorted(externos.items()):
        classe = d.get("bDeviceClass", "").lower()
        if classe in ("", "00"):
            classe = d.get("iface", "").lower()
        descricao = " ".join(x for x in (d.get("manufacturer", ""), d.get("product", "")) if x) or "(sem nome)"
        linhas.append(f"  [{nome}] {descricao}")
        linhas.append(f"      ID {d.get('idVendor', '?')}:{d.get('idProduct', '?')} | "
                      f"tipo: {CLASSES_USB.get(classe, 'desconhecido (' + (classe or '?') + ')')} | "
                      f"velocidade: {d.get('speed', '?')} Mb/s | pede ate: {d.get('bMaxPower', '?')}")
    if dispositivos:
        linhas.append(f"  Portas/hubs internos: {len(dispositivos) - len(externos)}")
    linhas.append("  Dica: procure o ID (ex.: 1a2b:3c4d) na internet para saber exatamente o que e.")

    # 2. Alimentacao que o proprio aparelho enxerga
    linhas.append("\n== ALIMENTACAO (o que o Stick informa) ==")
    fontes = blocos(tenta(alvo, LER_ENERGIA, 20))
    if not fontes:
        linhas.append("  O aparelho nao informa a alimentacao (comum em TV Stick).")
    for nome, f in sorted(fontes.items()):
        partes = [f"tipo {f.get('type', '?')}"]
        if "online" in f:
            partes.append("ligada" if f["online"] == "1" else "desligada")
        for chave, rotulo, un in (("voltage_now", "tensao", "V"), ("current_now", "corrente", "A"),
                                  ("current_max", "corrente max", "A")):
            v = em_unidade(f.get(chave), un)
            if v:
                partes.append(f"{rotulo} {v}")
        if f.get("health"):
            partes.append(f"estado {f['health']}")
        linhas.append(f"  {nome}: " + ", ".join(partes))
        try:
            volts = int(f.get("voltage_now", "")) / 1_000_000
            if f.get("online") == "1" and 1 < volts < 4.75:
                alertas.append(f"{nome} informa {volts:.2f} V, abaixo dos 4,75 V minimos da USB")
        except ValueError:
            pass
        if f.get("health", "").lower() in ("overvoltage", "dead", "unspecified failure", "cold", "overheat"):
            alertas.append(f"{nome} informa estado '{f['health']}'")

    # 3. Sinais no registro do sistema
    linhas.append("\n== SINAIS DE PROBLEMA NO REGISTRO DO SISTEMA ==")
    kernel = tenta(alvo, LER_KERNEL, 30)
    registro = [l for l in kernel.splitlines() if l.strip() and not l.startswith("(")]
    if not registro:
        linhas.append("  Nada encontrado (ou o aparelho nao deixa ler o registro do kernel).")
    else:
        linhas.extend("  " + l for l in registro)
        quedas = sum("disconnect" in l.lower() for l in registro)
        if any(re.search(r"under-?volt|brown-?out|low.?volt", l, re.I) for l in registro):
            alertas.append("o sistema registrou SUBTENSAO (falta de energia)")
        if any(re.search(r"over-?current", l, re.I) for l in registro):
            alertas.append("o sistema registrou SOBRECORRENTE: algum dispositivo USB puxa energia demais")
        if quedas >= 3:
            alertas.append(f"{quedas} desconexoes USB registradas: dispositivo caindo e voltando")

    # 4. Modo da porta USB e armazenamento
    linhas.append("\n== PORTA USB E ARMAZENAMENTO ==")
    for cmd in ("dumpsys usb | grep -iE 'connected|functions|power.?role|data.?role' | head -n 15; true",
                "sm list-volumes all 2>/dev/null; true"):
        linhas.extend("  " + l for l in tenta(alvo, cmd, 20).splitlines())

    # 5. Lado do computador
    linhas.append("\n== NO COMPUTADOR (adb devices -l) ==")
    try:
        lista = adb("devices", "-l", tempo=10).splitlines()[1:]
        linhas.extend("  " + l for l in lista if l.strip())
        if any(alvo not in l and " device " in f"{l} " for l in lista):
            linhas.append("  Ha outro aparelho conectado ao ADB (talvez o mesmo Stick pelo cabo).")
    except ErroADB as e:
        linhas.append(f"  (falhou: {e})")

    linhas.append("\n== CONCLUSAO ==")
    if alertas:
        linhas.extend("  [!] " + a for a in alertas)
    else:
        linhas.append("  Nenhum sinal de problema de USB ou energia nas leituras disponiveis.")
    linhas.append("  Atencao: quase nenhum Stick mede a energia que recebe da TV. Nao ter alerta aqui")
    linhas.append("  NAO prova que a alimentacao esta boa. O teste decisivo continua sendo o 'monitorar'")
    linhas.append("  ligado na USB da TV e depois no carregador de tomada.")

    texto = "\n".join(linhas)
    arq = PASTA / f"usb-{carimbo()}.txt"
    arq.write_text(texto, encoding="utf-8")
    print(texto)
    print(f"\nRelatorio salvo em: {arq.resolve()}")


def monitorar(alvo, args):
    arq = PASTA / f"monitor-{carimbo()}.csv"
    fim = time.monotonic() + args.minutos * 60
    anterior, visto_em = ligado_ha(alvo), time.monotonic()
    reinicios, quedas, fora, pico, ultima_temp = 0, 0, False, None, None
    print(f"Monitorando por {args.minutos:g} min. Deixe um video rodando. Ctrl+C encerra.")
    with arq.open("w", newline="", encoding="utf-8") as f:
        saida = csv.writer(f)
        saida.writerow(["hora", "evento", "ligado_seg", "memoria_mb", "temperatura_c"])

        def anota(evento, *valores):
            saida.writerow([datetime.now().strftime("%H:%M:%S"), evento, *valores])
            f.flush()

        try:
            while time.monotonic() < fim:
                try:
                    if fora:
                        conectar(alvo, refazer=True, espera=0)
                    atual, agora = ligado_ha(alvo), time.monotonic()
                    # Se tivesse ficado ligado, o contador teria crescido junto com o relogio.
                    if atual < anterior + (agora - visto_em) - 10:
                        reinicios += 1
                        print(f"\n[!] REINICIO {reinicios}, depois de cerca de {anterior / 60:.1f} min ligado. "
                              f"Ultima temperatura: {ultima_temp if ultima_temp is not None else 'desconhecida'}")
                        print(motivo_reinicio(alvo))
                        anota("REINICIO", f"{atual:.0f}", "", ultima_temp if ultima_temp is not None else "")
                    elif fora:
                        print("\nConexao voltou sem reinicio: foi so queda de Wi-Fi.")
                        anota("WIFI_VOLTOU", f"{atual:.0f}")
                    fora, anterior, visto_em = False, atual, agora
                    mem, ultima_temp = memoria_livre(alvo), temperatura(alvo)
                    if ultima_temp is not None:
                        pico = ultima_temp if pico is None else max(pico, ultima_temp)
                    anota("ok", f"{atual:.0f}", mem if mem is not None else "",
                          ultima_temp if ultima_temp is not None else "")
                    print(".", end="", flush=True)
                except ErroADB:
                    if not fora:
                        quedas += 1
                        anota("SEM_RESPOSTA")
                        print("\nSem resposta. Aguardando voltar...")
                    fora = True
                time.sleep(args.intervalo)
        except KeyboardInterrupt:
            pass
    print(f"\n\nRESUMO\n  Reinicios: {reinicios}\n  Perdas de conexao: {quedas}")
    print(f"  Temperatura maxima: {f'{pico:.0f} C' if pico is not None else 'sensor nao acessivel'}")
    if fora:
        print("  O aparelho terminou SEM RESPONDER. Olhe a TV: se desligou, travou ou reiniciou.")
        print("  Depois de reiniciar, alguns Sticks desligam o ADB por Wi-Fi ou trocam de IP;")
        print("  confira o IP em Configuracoes > Rede antes de concluir.")
    print(f"  Registro: {arq.resolve()}")
    print("Repita na USB da TV e na tomada. Se so reiniciar na TV, a causa e a alimentacao.")


def melhorar(alvo, _):
    arq = arquivo_backup(alvo)
    backup = ler_backup(arq)
    print("Ajustes propostos (todos reversiveis com 'desfazer'):")
    for _, chave, valor, porque in AJUSTES:
        print(f"  - {chave} = {valor}: {porque}")
    if confirma("Aplicar?"):
        for grupo, chave, valor, _ in AJUSTES:
            nome = f"{grupo}/{chave}"
            try:
                original = shell(alvo, f"settings get {grupo} {chave}")
                if original == valor:
                    print(f"  OK    {chave} (ja estava assim)")
                    continue
                if nome not in backup["ajustes"]:  # nunca sobrescreve o original
                    backup["ajustes"][nome] = original
                    salvar_backup(arq, backup)  # salva ANTES de mudar
                shell(alvo, f"settings put {grupo} {chave} {shlex.quote(valor)}")
                ok = shell(alvo, f"settings get {grupo} {chave}") == valor
                print(f"  {'OK   ' if ok else 'FALHA'} {chave} (era {original})")
            except ErroADB as e:
                print(f"  FALHA {chave}: {e}")
    if confirma("Limpar o cache dos aplicativos? (nao apaga contas nem dados)"):
        try:
            shell(alvo, "pm trim-caches 999G", 180)
            print("  OK    limpeza de cache solicitada")
        except ErroADB as e:
            print(f"  FALHA {e}")
    print(f"Backup dos valores originais: {arq.resolve()}")


def apps(alvo, _):
    desligados = set(instalados(alvo, desativados=True))
    guardados = protegidos(alvo)
    print("Aplicativos que nao sao do sistema:")
    for p in instalados(alvo):
        marca = " [DESATIVADO]" if p in desligados else (" [NAO MEXER: tela inicial/teclado]" if p in guardados else "")
        print(f"  {p}{marca}")
    print("\nPesquise o nome antes de desativar. Para desativar: python tvstick.py IP desativar NOME")


def desativar(alvo, args):
    pacote = (args.pacote or "").strip()
    if not pacote:
        raise ErroADB("informe o nome do pacote (veja o comando 'apps')")
    if not NOME_PACOTE.fullmatch(pacote):
        raise ErroADB(f"'{pacote}' nao parece nome de pacote (exemplo: com.empresa.app)")
    if pacote not in instalados(alvo):
        raise ErroADB("pacote nao encontrado ou de sistema; por seguranca, nao mexo nele")
    if pacote in protegidos(alvo):
        raise ErroADB("esse aplicativo e a tela inicial ou um teclado; desativa-lo pode travar a TV")
    if pacote in instalados(alvo, desativados=True):
        print("Esse aplicativo ja esta desativado.")
        return
    if not confirma(f"Desativar {pacote}?"):
        return
    arq = arquivo_backup(alvo)
    backup = ler_backup(arq)
    if pacote not in backup["apps"]:
        backup["apps"].append(pacote)
        salvar_backup(arq, backup)  # salva ANTES de mudar
    resposta = shell(alvo, f"pm disable-user --user 0 {shlex.quote(pacote)}")
    if pacote in instalados(alvo, desativados=True):
        print(f"  OK    {pacote} desativado. Para voltar: python tvstick.py IP desfazer")
    else:
        raise ErroADB(f"o aparelho nao desativou o aplicativo. Resposta: {resposta}")


def desfazer(alvo, _):
    arq = arquivo_backup(alvo)
    backup = ler_backup(arq)
    if not backup["ajustes"] and not backup["apps"]:
        print("Nada para desfazer neste aparelho.")
        return
    print("Sera restaurado:")
    for nome, valor in backup["ajustes"].items():
        print(f"  - {nome.split('/', 1)[-1]} volta para {valor}")
    for p in backup["apps"]:
        print(f"  - reativar {p}")
    if not confirma("Restaurar?"):
        return
    for nome, valor in list(backup["ajustes"].items()):
        try:
            grupo, chave = nome.split("/", 1)
            if valor in ("null", ""):
                try:
                    shell(alvo, f"settings delete {grupo} {chave}")
                except ErroADB:  # aparelhos antigos sem 'settings delete'
                    pass
                certo = shell(alvo, f"settings get {grupo} {chave}") in ("null", "")
                if not certo:
                    raise ErroADB("o aparelho nao apagou o ajuste")
            else:
                shell(alvo, f"settings put {grupo} {chave} {shlex.quote(valor)}")
                if shell(alvo, f"settings get {grupo} {chave}") != valor:
                    raise ErroADB("o aparelho nao aceitou o valor original")
            del backup["ajustes"][nome]
            salvar_backup(arq, backup)
            print(f"  OK    {chave}")
        except (ErroADB, ValueError) as e:
            print(f"  FALHA {nome}: {e}")
    for p in list(backup["apps"]):
        try:
            if p in instalados(alvo):  # se foi desinstalado, nao ha o que reativar
                shell(alvo, f"pm enable {shlex.quote(p)}")
                if p in instalados(alvo, desativados=True):
                    raise ErroADB("o aparelho nao reativou o aplicativo")
            backup["apps"].remove(p)
            salvar_backup(arq, backup)
            print(f"  OK    {p}")
        except ErroADB as e:
            print(f"  FALHA {p}: {e}")
    if backup["ajustes"] or backup["apps"]:
        print("Algo ficou pendente; rode 'desfazer' de novo depois.")


# ---------------------------------------------------------------- entrada

def ler_alvo(texto):
    """Aceita 192.168.0.50 ou 192.168.0.50:5555 e devolve 'ip:porta'."""
    ip, _, porta = texto.strip().partition(":")
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        return None
    porta = porta or "5555"
    if not porta.isdigit() or not 1 <= int(porta) <= 65535:
        return None
    return f"{ip}:{int(porta)}"


def main():
    acoes = {f.__name__: f for f in (diagnostico, usb, monitorar, melhorar, apps, desativar, desfazer)}
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("ip", help="IP do Stick, com porta opcional (padrao 5555)")
    p.add_argument("acao", choices=list(acoes))
    p.add_argument("pacote", nargs="?")
    p.add_argument("--minutos", type=float, default=60)
    p.add_argument("--intervalo", type=float, default=5)
    args = p.parse_args()
    alvo = ler_alvo(args.ip)
    if not alvo:
        p.error("IP invalido. Exemplo: 192.168.0.50 ou 192.168.0.50:5555")
    if not args.minutos > 0:
        p.error("--minutos precisa ser maior que zero")
    if not args.intervalo >= 1:
        p.error("--intervalo precisa ser de pelo menos 1 segundo")
    if not shutil.which("adb"):
        sys.exit("ADB nao encontrado. Instale o Android platform-tools e coloque a pasta no PATH.")
    try:
        PASTA.mkdir(exist_ok=True)
        iniciar_servidor()
        conectar(alvo)
        acoes[args.acao](alvo, args)
    except ErroADB as e:
        sys.exit(f"ERRO: {e}")
    except OSError as e:
        sys.exit(f"ERRO ao gravar arquivos em {PASTA.resolve()}: {e}")
    except KeyboardInterrupt:
        sys.exit("\nCancelado.")


if __name__ == "__main__":
    main()
