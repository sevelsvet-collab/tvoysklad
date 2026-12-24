"""Замер архива печатных форм (apps/documents/archive.py) на полном наборе документов.

Выполняется, только если задана переменная ARCHIVE_LOAD_DIR — папка для отчёта и архивов; в обычных
прогонах тест пропускается. Данные — синтетические, во временной тестовой базе; рабочие документы не
читаются. Архивы собираются тем же путём, что и в программе, движком этой машины: время Chromium на
компьютере разработчика ничего не говорит о WeasyPrint сервера. На проверочной версии:

    PDF_TEST_ENGINE=weasyprint ARCHIVE_LOAD_DIR=<новая пустая папка> python manage.py test apps.documents.tests_archive_load

Отчёт (report.txt): время на архив и на документ, самый долгий документ, размер файла, память процесса
(Linux: сейчас и наибольшая за всё время). Предел времени на замер снят, чтобы увидеть полное время;
«не уложился» — в программе такой набор получит отказ. ARCHIVE_LOAD_LINES — свой список числа строк.
"""
import os
import pathlib
import platform
import shutil
import tempfile
import time
from unittest import mock

from django.test import override_settings

from . import archive
from . import views as print_views
from .tests_archive import INVOICE_FORMS, INVOICES, SHIPMENT_FORMS, SHIPMENTS, ArchiveWorld, close
from .tests_torg12_pages import ENGINE_ENV, _png

LOAD_ENV, LINES_ENV = "ARCHIVE_LOAD_DIR", "ARCHIVE_LOAD_LINES"


def memory():
    """(занято сейчас, наибольшее) в МБ по данным Linux; иначе None."""
    try:
        status = pathlib.Path("/proc/self/status").read_text()
    except OSError:
        return None
    values = dict(line.split(":", 1) for line in status.splitlines())
    return tuple(int(values[key].split()[0]) // 1024 for key in ("VmRSS", "VmHWM"))


class ArchiveLoad(ArchiveWorld):
    def setUp(self):
        if not os.environ.get(LOAD_ENV):
            self.skipTest(f"замер архива — только с {LOAD_ENV}=<папка>")
        super().setUp()
        self.out = pathlib.Path(os.environ[LOAD_ENV])
        self.out.mkdir(parents=True, exist_ok=True)
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings = override_settings(MEDIA_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        # размеры картинок — как у сканов подписи и печати с прозрачным фоном
        self.org.signature.save("s.png", _png(900, 360, lambda d: d.line(
            [(30, 300), (240, 60), (450, 270), (660, 45), (870, 240)], fill=(20, 40, 160, 255), width=14)), save=False)
        self.org.stamp.save("p.png", _png(900, 900, lambda d: d.ellipse(
            [15, 15, 885, 885], outline=(30, 60, 200, 255), width=20)), save=False)
        self.org.save()

    def test_measure(self):
        sizes = [int(item) for item in os.environ.get(LINES_ENV, "3,20,45,105").split(",")]
        render_pdf, engines, spent = print_views.render_pdf, set(), []

        def recording(html, base_url=None):
            started = time.perf_counter()
            pdf, engine = render_pdf(html, base_url=base_url)
            spent.append(time.perf_counter() - started)
            engines.add(engine)
            return pdf, engine

        self.fill_bank()                    # без банковских реквизитов QR-код не печатается
        report = self.out / "report.txt"
        report.write_text("", encoding="utf-8")

        def line(text):
            print(text)
            with report.open("a", encoding="utf-8") as fh:      # сразу: при сбое видно, что успели измерить
                fh.write(text + "\n")

        line(f"Документов в архиве: {archive.MAX_DOCUMENTS}; предел времени {archive.MAX_SECONDS} с, "
             f"размера {archive.MAX_BYTES // 1024 ** 2} МБ")
        line(f"Python {platform.python_version()}, {platform.system()} {platform.machine()}, процессоров {os.cpu_count()}")
        line("строк | форма | архив, с | PDF в среднем, с | самый долгий, с | файл, КБ | память сейчас / наибольшая, МБ | предел")
        limit = archive.MAX_SECONDS
        with mock.patch.object(print_views, "render_pdf", recording), mock.patch.object(archive, "MAX_SECONDS", 3600):
            for series, count in enumerate(sizes, 1):
                numbers = [f"{series}{n:04d}" for n in range(1, archive.MAX_DOCUMENTS + 1)]
                # последняя строка — услуга: акту есть что печатать
                lines = [(self.cable, str(n), "1234.50", "20") for n in range(1, count)] + [(self.delivery, "1", "500", "20")]
                shipments = [self.make_shipment(number, lines=lines) for number in numbers]
                invoices = [self.make_invoice(number) for number in numbers]
                for invoice in invoices:
                    for product, quantity, price, vat in lines[1:]:
                        invoice.lines.create(product=product, quantity=quantity, price=price, vat_rate=vat)
                for url_name, form, documents in [(INVOICES, form, invoices) for form in INVOICE_FORMS] + [
                        (SHIPMENTS, form, shipments) for form in SHIPMENT_FORMS]:
                    spent.clear()
                    started = time.perf_counter()
                    response = self.ask(url_name, form, documents)
                    body = b"".join(response.streaming_content)
                    total = time.perf_counter() - started
                    close(response)
                    self.assertEqual(len(spent), archive.MAX_DOCUMENTS)
                    (self.out / f"{form}_{count}_lines.zip").write_bytes(body)
                    used = memory()
                    line(f"{count:5d} | {form:13s} | {total:8.1f} | {sum(spent) / len(spent):7.2f} | {max(spent):7.2f} | "
                         f"{len(body) // 1024:6d} | {f'{used[0]} / {used[1]}' if used else 'нет данных'} | "
                         f"{'уложился' if total <= limit else 'НЕ УЛОЖИЛСЯ'}")
        line(f"Движок PDF: {', '.join(sorted(engines))}")
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engines, {required})
