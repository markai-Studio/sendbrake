# sendbrake

**Tu agente de código se para antes de que algo salga de tu ordenador, hasta que una persona dice sí a esa acción exacta.**

**Es para agentes de programación, en concreto Claude Code. No sirve para cualquier asistente:** en aplicaciones de chat como ChatGPT o la de Claude no hace nada.

`git push`, `npm publish`, un correo, un mensaje de Slack, un despliegue, un pago: se abre una ventana que dice, en palabras normales, qué quiere hacer tu asistente y hacia dónde, con la orden exacta debajo. *Sí, solo esta vez* deja pasar solo esa llamada. Todo lo demás es un no: cerrarla, no contestar, no tener pantalla, un fallo.

![La ventana en español: «Tu asistente quiere enviar esto fuera de tu computador», con el destino, la orden exacta y los botones «No» y «Sí, solo esta vez»](capturas/ventana-es.png)

La ventana sale en español, italiano o inglés, según el idioma de tu sistema (inglés si es otro).

Un solo archivo de Python. Sin dependencias, sin cuenta y sin servidor. macOS, y Linux con `zenity` (Linux aún sin probar).

> Estado: versión temprana. Todavía se le escapan algunos casos claros, y dentro de Claude Code solo lo ha probado una persona, con una versión anterior de la ventana. Ver [Límites](#límites).

## Instalación

Desde la carpeta de tu proyecto:

```bash
curl -fsSL https://raw.githubusercontent.com/markai-studio/sendbrake/main/sendbrake.py -o ~/.sendbrake.py && python3 ~/.sendbrake.py install
```

Añade un hook a `.claude/settings.json`. Con `install --global` cubre todos tus proyectos. Para quitarlo, borra esa entrada.

## Míralo funcionar

`check` dice qué pasaría. No ejecuta ni pregunta nada.

```console
$ python3 sendbrake.py check "git commit -m 'ready to push'"
passes
$ python3 sendbrake.py check "G=git; \$G push"
STOPS: git push
$ python3 sendbrake.py check "curl -X POST http://localhost:3000/send -d hi"
passes
$ python3 sendbrake.py check "curl -d hi http://localhost.example.com"
STOPS: HTTP write
```

También abre lo que el comando ejecuta: scripts de shell, Python, Node y otros, cuadernos, `package.json`, Makefiles y otros archivos de tareas, y comandos de frameworks.

## Lo que vale un sí

- **Una llamada.** El sí es la respuesta a la ventana. No se guarda, así que no se puede reutilizar, no caduca a medias y no se puede falsificar en un fichero.
- **Esa llamada exacta.** Si cambia una opción, vuelve a preguntar. Si un script que leyó cambia mientras decides, el sí queda anulado.

## Límites

Es un freno, no una caja cerrada ni una garantía. Lee la llamada antes de que se ejecute; no vigila la red.

- En una tanda ciega de 175 casos, escrita por otro agente y pasada una sola vez, paró 79 de 85 salidas claras (93 %) y 7 de 10 disfrazadas, con 4 falsas alarmas en 80 llamadas normales. Las seis que escaparon eran scripts, tareas de proyecto y un contenedor (Fastlane, Snakemake, Deno, gulp por FTP, un script de Playwright y Docker Compose).
- **El destino sale cuando es seguro:** en un `git push` normal, la dirección real del remoto. Si la orden puede cambiarlo por el camino, la ventana dice que no lo sabe.
- **Una orden larga sale recortada en la ventana,** y dice cuántos caracteres faltan. Los usuarios y contraseñas dentro de una dirección salen como `•••`; otras claves escritas en la orden sí se ven.
- **Se fía de `--dry-run`** si el script lo menciona. No comprueba que lo respete.
- **No ve:** programas compilados, paquetes instalados, hooks de git, casi todo el código que lanzan los tests o los servidores de desarrollo, ni datos escondidos en un GET normal o en una consulta DNS.
- **Agentes en el navegador:** un clic por coordenadas o la tecla Intro no dicen qué pulsan, así que pasan.
- **Un agente empeñado en saltárselo puede.** Corre con tu usuario: podría apagar el hook con código disfrazado, o hacer que un programa pulse la ventana si tu terminal puede controlar la pantalla. Los intentos evidentes se paran. Para más, usa ajustes administrados, otro usuario o un entorno aislado.
- Si solo quieres cubrir unos pocos comandos conocidos, las reglas `ask` de Claude Code son más sencillas. Usa las dos cosas.
- Codex usa un formato de hook parecido. Sin probar.

## Quién lo hizo

Lo escribieron agentes de IA, dirigidos y probados por Juan Carlos Ortega.

MIT © Markai Studio
