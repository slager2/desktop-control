# desktop-control

MCP-сервер, через который Claude Code видит экран и управляет Linux-десктопом (X11).
Идея взята из Freefall, но без своей модели: мозг тут сам Claude, сервер только «руки и глаза».
Клики, ввод через буфер и AT-SPI перенесены из Slager.

## Инструменты
- `screenshot(grid)` — снимок экрана 1366px, красный круг = курсор, `grid=True` — сетка 100px с подписями
- `zoom(x0,y0,x1,y1)` — область в полном разрешении, чтобы читать мелкий текст
- `click`, `move_mouse`, `drag`, `scroll` — мышь (координаты в пикселях снимка, сервер сам пересчитывает)
- `type_text(text, enter)` — любой язык, через буфер обмена (буфер потом восстанавливается; в терминалах ctrl+shift+v)
- `key(combo)` — клавиши в формате xdotool: `ctrl+l`, `Return`, `alt+Tab`
- `list_windows`, `focus_window`, `launch` — окна и приложения
- `ui_find`, `ui_click`, `read_text` — дерево доступности AT-SPI: кнопки и текст без скриншотов
- `wait`, `cursor_position`, `resume`
- У всех действий есть `look=True`: сразу вернуть скриншот после действия

## Безопасность
- Если ты двинул мышь во время работы агента, он встаёт на паузу. Продолжает только после `resume`.
- Поля паролей `ui_click` не трогает; пароли, капчи и оплаты остаются за человеком.

## Установка
```bash
python3 -m venv --system-site-packages .venv   # pyatspi берётся из системы
.venv/bin/pip install "mcp>=1.9,<2" mss
claude mcp add desktop -s user -- ~/desktop-control/.venv/bin/python ~/desktop-control/server.py
```
Переменная `DESKTOP_SHOT_WIDTH` меняет ширину снимка (по умолчанию 1366).
