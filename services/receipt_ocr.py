"""Local OCR hints only. Never verifies a bank transfer or changes payment status.

Install requirements and place fas/eng/ara.traineddata from tesseract-ocr/
tessdata_fast in .ocr-models, or set OCR_DATA_DIR to a prepared tessdata directory.
No runtime downloads or external OCR APIs. Missing models safely require review.
"""
import logging
import os
import re
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from services.common import DIGITS

log = logging.getLogger(__name__)
AMOUNT = re.compile(r'(?<![\d.,٬٫،])(?P<number>\d{1,3}(?:[.,٬، \u00a0]\d{3})+|\d+)\s*'
    r'(?P<scale>هزار|میلیون)?\s*(?P<unit>ریال|تومان|تومن|IRR|IRT|rials?|tomans?)(?!\w)', re.I)


def extract_amount(lines):
    """Parse explicit currency labels conservatively; amounts are integer IRR."""
    candidates, cards, ambiguous_unit = [], [], False
    for content, confidence in lines:
        content=content.translate(DIGITS).replace('ي','ی').replace('ك','ک').replace('\u200c',' ')
        if re.search(r'مقصد|گیرنده|destination',content,re.I) and confidence>=85:
            cards += [re.sub(r'[^0-9]','',m) for m in re.findall(r'(?<!\d)(?:\d[ -]?){15}\d(?!\d)',content)]
        if re.search(r'موجودی|مانده|کارمزد|balance|fee',content,re.I):
            continue
        if re.search(r'(ریال|تومان|تومن|IRR|IRT)\s*(?:[/|]|یا|or)\s*(ریال|تومان|تومن|IRR|IRT)',content,re.I):
            ambiguous_unit=True
        for match in AMOUNT.finditer(content):
            value=int(re.sub(r'[^0-9]','',match['number']))
            value *= {'هزار':1000,'میلیون':1_000_000}.get(match['scale'],1)
            if match['unit'].lower() in {'تومان','تومن','irt','toman','tomans'}:
                value *= 10
            if 0 < value <= 10**15:
                candidates.append((value,int(confidence)))
    amounts={v for v,_ in candidates}
    confidence=min((c for _,c in candidates),default=None)
    status='unreadable' if not amounts else 'ambiguous' if len(amounts)!=1 or ambiguous_unit else 'low_confidence' if confidence<85 else 'detected'
    return {'status':status,'amount':next(iter(amounts)) if len(amounts)==1 else None,
            'confidence':confidence,'cards':sorted(set(cards)),'flags':[]}


def read_image(content):
    result={'status':'unavailable','amount':None,'confidence':None,'cards':[],'flags':[]}
    folder=Path(os.environ.get('OCR_DATA_DIR',Path(__file__).resolve().parents[1]/'.ocr-models'))
    if not all((folder/(lang+'.traineddata')).is_file() for lang in ('fas','eng','ara')):
        log.warning('receipt_ocr_unavailable reason=models')
        return result
    try:
        import tesserocr
        with Image.open(BytesIO(content)) as original:
            img=ImageOps.exif_transpose(original).convert('RGB')
            # Limit OCR work independently from receipt validation; keep original
            # evidence untouched. OCR may be unreadable after scaling -> review.
            img.thumbnail((2600,2600))
            with tesserocr.PyTessBaseAPI(path=str(folder),lang='fas+eng+ara',psm=tesserocr.PSM.AUTO) as api:
                api.SetImage(img)
                if not api.Recognize(timeout=10000):
                    log.warning('receipt_ocr_unavailable reason=timeout')
                    return result
                iterator=api.GetIterator()
                lines=[]
                if iterator:
                    for word in tesserocr.iterate_level(iterator,tesserocr.RIL.WORD):
                        if word.IsAtBeginningOf(tesserocr.RIL.TEXTLINE):
                            lines.append([word.GetUTF8Text(tesserocr.RIL.TEXTLINE) or '',100])
                        if lines:
                            lines[-1][1]=min(lines[-1][1],word.Confidence(tesserocr.RIL.WORD))
                return extract_amount(lines)
    except (ImportError,RuntimeError,OSError,ValueError):
        log.warning('receipt_ocr_unavailable reason=engine')
        return result


def assess(result, expected, destination):
    result=dict(result or {'status':'unavailable','amount':None,'confidence':None,'cards':[]})
    result['flags']=list(result.get('flags',[]))
    if result.get('status')=='detected':
        result['status']='match' if type(result.get('amount')) is int and result['amount']==expected else 'mismatch'
    if destination and result.get('cards') and destination not in result['cards']:
        result['flags'].append('destination_mismatch')
    # Store only the mismatch flag; card numbers recognized in screenshots need
    # not become another copy of private data in the database.
    result.pop('cards',None)
    return result


def message(result):
    if result and result.get('status')=='mismatch':
        return '❌ مبلغ تشخیص‌داده‌شدهٔ رسید با مبلغ موردنیاز مطابقت ندارد؛ رسید برای بررسی و درخواست اصلاح ثبت شد.'
    if result and result.get('status')=='match':
        return '✅ مبلغ تشخیص‌داده‌شده با مبلغ موردنیاز مطابقت دارد؛ پرداخت هنوز در انتظار بررسی حساب بانکی است.'
    return '⚠️ مبلغ رسید با اطمینان قابل تشخیص نیست؛ رسید برای بررسی بیشتر ثبت شد.'
