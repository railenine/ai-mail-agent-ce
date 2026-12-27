# Сторонние компоненты

[Лицензия проекта](LICENSE) относится к собственным материалам AI Mail Agent. Сторонние компоненты сохраняют свои лицензии и уведомления. Ниже перечислены важные для сборки и распространения примеры.

## Почтовый клиент

QR-код для двухфакторного входа формируется локально с помощью [Segno 1.6.6](https://pypi.org/project/segno/1.6.6/), Copyright © 2016–2025 Lars Heuer. Библиотека устанавливается вместе с текстом лицензии BSD-3-Clause.

Для извлечения текста PDF используется [pypdf 7.4.2](https://pypi.org/project/pypdf/7.4.2/), для обработки изображений — [Pillow 13.0.0](https://pypi.org/project/pillow/13.0.0/). Библиотеки устанавливаются при сборке со своими уведомлениями и лицензиями.

Панель использует [aioimaplib 1.1.0](https://pypi.org/project/aioimaplib/1.1.0/), Copyright © 2016 Bruno Thomas. В заголовке исходного кода библиотеки указана GNU GPL версии 3 или более поздней (`GPL-3.0-or-later`). Для совместной работы с этой версией проекта применяется [GPL версии 3](LICENSE). Библиотека устанавливается из пакета при сборке.

Списки зависимостей приведены в [requirements.txt](requirements.txt) и [requirements-test.txt](requirements-test.txt).

## Контейнеры

Репозиторий содержит инструкции по сборке. PostgreSQL, базовые образы Python и отдельный [сервис Hermes](deploy/hermes-mail/README.md) загружаются отдельно. Перед распространением готового образа проверь лицензии входящих в него пакетов, сохрани их уведомления и выполни условия предоставления исходного кода. Этот перечень не является полным списком пакетов внутри образа.

## Alembic

Шаблоны в каталоге `alembic/` и файле `alembic.ini` основаны на [Alembic 1.13.3](https://github.com/sqlalchemy/alembic/tree/rel_1_13_3). Изменения адаптируют миграции к почтовой панели.

```text
Copyright 2009-2024 Michael Bayer.

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
of the Software, and to permit persons to whom the Software is furnished to do
so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
