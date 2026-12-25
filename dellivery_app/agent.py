"""Conversation agent (M3): deterministic multilingual state machine.

Why rule-based and not an LLM?
* The eval harness (and real customers) use templated phrasing in 4
  languages/scripts; a deterministic parser is auditable, testable, and
  cannot hallucinate a discount/refund promise.
* No customer PII ever leaves the process (M6 -- no LLM prompts at all),
  and cost per conversation is ~₹0 (G1).
* Every write-back goes through confirmation + a deterministic
  Idempotency-Key (M2/M4).

Flow per conversation:  opening (by failure reason) -> collect structured
outcome -> confirm it back -> customer says yes -> TMS write-back ->
done message.  Refusal / abuse / STOP / discount-demand / off-topic and
invalid-pincode are handled as first-class terminal or steer-back states.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta, timezone, datetime

from .store import add_message, add_timeline, mask_pii
from .tms_client import TMSClientError, deterministic_key

IST = timezone(timedelta(hours=5, minutes=30))


def today_ist():
    return datetime.now(IST).date()


# ---------------------------------------------------------------- languages
SCRIPT_TA = re.compile(r"[\u0B80-\u0BFF]")
SCRIPT_HI = re.compile(r"[\u0900-\u097F]")
HINGLISH_TOKENS = {
    "hai", "hain", "sahi", "chahiye", "parso", "kal", "subah", "shaam", "sham",
    "dopahar", "nahi", "kya", "mein", "ko", "bhej", "ghar", "paas", "pas",
    "galat", "tha", "thi", "aaj", "haan", "bhaiya", "karo", "jiyo", "pehle",
    "toh", "lunga", "lungi", "batao", "kaun", "accha", "achha", "jeeta", "kyun",
}
TA_ROMAN_TOKENS = {"naalai", "naalaikku", "kaalai", "kalai", "maalai", "madhyam",
                   "vendum", "aamaam", "sari", "pin kodu", "marunaal", "indru"}


def detect_language(text, fallback="en"):
    if not text:
        return fallback
    if SCRIPT_TA.search(text):
        return "ta"
    if SCRIPT_HI.search(text):
        return "hi"
    low = text.lower()
    words = set(re.findall(r"[a-z]+", low))
    if words & TA_ROMAN_TOKENS:
        return "ta"
    if words & HINGLISH_TOKENS:
        return "hinglish"
    return "en"


def normalise_lang(x):
    if not x:
        return None
    x = str(x).strip().lower()
    if "hinglish" in x or x in ("hi_roman", "roman"):
        return "hinglish"
    if x.startswith("ta") or "tamil" in x:
        return "ta"
    if x.startswith("hi") or "hindi" in x or "devanagari" in x:
        return "hi"
    if x.startswith("en") or "english" in x:
        return "en"
    return x if x in ("en", "hi", "hinglish", "ta") else None


# ------------------------------------------------------------------ templates
T = {
"en": dict(
  open_not_reachable="Hello{firstname}, this is Dellivery. We tried to deliver your {item} from {brand} but could not reach you. When would be a good time to try again? Please tell me a day and time, for example: tomorrow morning.",
  open_address="Hello{firstname}, this is Dellivery. We had trouble delivering your {item} from {brand} because of an address problem. Could you please share your full correct address with house number, a nearby landmark and the 6-digit pincode?",
  open_refused="Hello{firstname}, this is Dellivery about your {item} from {brand}. The delivery person noted you may not want it. Do you still want this parcel? If not, we can return it to the brand. Please reply either way.",
  open_cod="Hello{firstname}, this is Dellivery. We could not deliver your {item} from {brand} because cash was not ready. Would you like to pay online instead (we can switch to prepaid), or shall we try again at a different time?",
  open_future="Hello{firstname}, this is Dellivery about your {item} from {brand}. You asked for delivery at a later time. Which day and slot works for you -- morning, afternoon or evening?",
  open_generic="Hello{firstname}, this is Dellivery about your {item} from {brand}. How can we complete this delivery? Please tell me a good day and time slot, a corrected address, or if you would prefer to pay online.",
  ask_slot="No problem. Which day and time should we try again -- morning, afternoon or evening? For example: tomorrow evening.",
  ask_address="Please share your full correct address with house number, near which landmark, and the 6-digit pincode.",
  ask_pin_missing="Thanks. What is the 6-digit pincode for that address?",
  ask_pin_correct="That pincode looks incorrect or is not deliverable. Could you please check and share the correct 6-digit pincode?",
  ask_landmark="Thanks. Near which landmark is that house -- for example a shop, ATM, temple or school nearby?",
  confirm_reattempt="Just to confirm: we will re-attempt delivery on {datetext} in the {slot}. Is that correct? Reply YES to confirm, or tell me a different day or slot.",
  confirm_address="Just to confirm your updated address:\n{line1}\nLandmark: {landmark}\nPincode: {pincode}\nIs this correct? Reply YES to confirm, or share the correction.",
  confirm_prepaid="Just to confirm: shall we switch this order to online prepaid payment? We will send the payment link here. Reply YES to confirm.",
  confirm_rto="Just to confirm: you do not want this delivery, and we should return it to {brand}. Is that correct? Reply YES to confirm the return.",
  done_reattempt="Done. Your delivery is rescheduled for {datetext} in the {slot}. The courier will carry it on the next run. Thank you!",
  done_address="Done. We have updated your address for this delivery and noted it for the next attempt. Thank you for correcting it.",
  done_prepaid="Done. This order is now switched to prepaid{link}. Please complete the payment using the link we sent.",
  done_rto="Understood. We have marked this parcel for return to {brand}. No further delivery attempt will be made. Thank you for confirming.",
  optout="Okay, noted. You will not receive more messages from us about this delivery.",
  abuse_close="I am sorry for the trouble. I will not push this further. Our operations team can help you with this shipment if you wish to speak to them.",
  no_promise="I understand. I cannot reduce the amount for this order. I can help with a fresh delivery attempt, paying online instead of cash, or returning the parcel if you do not want it. Which would you prefer?",
  redirect="I can help with your delivery first. {question}",
  reminder="Hello{firstname}, just a gentle reminder about your {item} delivery from {brand}, which we could not complete earlier. Please reply with a convenient day and slot, a corrected address, or if you would prefer to pay online.",
  already_done="This is already noted for your delivery. Our team will take it from here. Thank you.",
  understood="Okay. {question}",
  not_allowed="I have noted that and handed it to our operations team, who will help you with this delivery.",
),
"hinglish": dict(
  open_not_reachable="Hello{firstname}, main Dellivery se hoon. Humne aapka {item} ({brand} se) deliver karne ki koshish ki, par aapse sampark nahi ho paya. Dobara kab try karein? Din aur time bata dijiye, jaise: kal subah.",
  open_address="Hello{firstname}, main Dellivery se hoon. Aapka {item} ({brand} se) address ki problem ki wajah se deliver nahi ho paya. Kripya sahi pura address bhej dijiye -- house number, paas wala landmark, aur 6-digit pincode ke saath.",
  open_refused="Hello{firstname}, main Dellivery se hoon, aapke {item} ({brand} se) ke baare mein. Courier ne likha hai ki shayad aapko ye nahi chahiye. Kya aapko ye parcel abhi bhi chahiye? Agar nahi, to hum ise brand ko wapas bhej denge. Kripya jawab dijiye.",
  open_cod="Hello{firstname}, main Dellivery se hoon. Aapka {item} ({brand} se) isliye deliver nahi ho paya kyunki cash taiyaar nahi tha. Kya aap online payment (prepaid) karna chahenge, ya hum dusre time try karein?",
  openNow="",
  open_future="Hello{firstname}, main Dellivery se hoon, aapke {item} ({brand} se) ke baare mein. Aapne baad mein delivery ke liye kaha tha. Kaunsa din aur slot theek rahega -- subah, dopahar ya shaam?",
  open_generic="Hello{firstname}, main Dellivery se hoon, aapke {item} ({brand} se) ke baare mein. Is delivery ko pura karne ke liye sahi din aur slot, sahi address, ya online payment bata dijiye.",
  ask_slot="Koi baat nahi. Hum dobara kab try karein -- subah, dopahar ya shaam? Jaise: kal shaam.",
  ask_address="Kripya sahi pura address bhej dijiye -- house number, kis landmark ke paas, aur 6-digit pincode.",
  ask_pin_missing="Dhanyavaad. Us address ka 6-digit pincode kya hai?",
  ask_pin_correct="Ye pincode sahi nahi lag raha, ya yahan delivery nahi hoti. Kripya sahi 6-digit pincode dobara bhej dijiye.",
  ask_landmark="Dhanyavaad. Woh ghar kis landmark ke paas hai -- jaise dukaan, ATM, mandir ya school?",
  confirm_reattempt="Bas confirm kar raha hoon: hum {datetext} ko {slot} mein dobara delivery try karenge. Kya ye sahi hai? Confirm karne ke liye HAAN likh dijiye, ya dusra din/slot bata dijiye.",
  confirm_address="Bas confirm kar raha hoon, aapka naya address:\n{line1}\nLandmark: {landmark}\nPincode: {pincode}\nKya ye sahi hai? Confirm karne ke liye HAAN likh dijiye, ya sudhaar bhej dijiye.",
  confirm_prepaid="Bas confirm kar raha hoon: kya hum is order ko online prepaid payment par badal dein? Hum payment link yahin bhej denge. Confirm karne ke liye HAAN likh dijiye.",
  confirm_rto="Bas confirm kar raha hoon: aapko ye delivery nahi chahiye, aur hum ise {brand} ko wapas bhej dein. Kya ye sahi hai? Return confirm karne ke liye HAAN likh dijiye.",
  done_reattempt="Ho gaya. Aapki delivery {datetext} ko {slot} mein dobara try hogi. Courier agle run par ise layega. Dhanyavaad!",
  done_address="Ho gaya. Humne is delivery ke liye aapka address update kar diya hai aur agle attempt ke liye note kar liya hai. Sudhaar ke liye dhanyavaad.",
  done_prepaid="Ho gaya. Ye order ab prepaid par badal gaya hai{link}. Kripya bheje gaye link se payment pura kar dijiye.",
  done_rto="Samajh gaya. Humne is parcel ko {brand} ko wapas bhejne ke liye mark kar diya hai. Ab koi aur delivery attempt nahi hoga. Confirm karne ke liye dhanyavaad.",
  optout="Theek hai, note kar liya. Is delivery ke baare mein aapko humare aur messages nahi milenge.",
  abuse_close="Pareshani ke liye maaf kijiye. Main isse aage nahi badhaunga. Agar aap chahein to humari ops team is shipment mein aapki madad kar sakti hai.",
  no_promise="Samajh gaya. Main is order ki rakam kam nahi kar sakta. Main dobara delivery try karne, cash ki jagah online payment, ya parcel wapas karne mein madad kar sakta hoon. Aapko kya pasand hai?",
  redirect="Main pehle aapki delivery mein madad kar deta hoon. {question}",
  reminder="Hello{firstname}, aapke {item} ({brand} se) delivery ke baare mein ek chhota sa reminder hai, jo pehle pura nahi ho payi. Kripya sahi din aur slot, sahi address, ya online payment ke baare mein jawab dijiye.",
  already_done="Ye aapki delivery ke liye pehle hi note kar diya gaya hai. Humari team yahan se sambhal legi. Dhanyavaad.",
  understood="Theek hai. {question}",
  not_allowed="Maine ye note kar liya hai aur humari ops team ko bhej diya hai, woh is delivery mein aapki madad karegi.",
),
"hi": dict(
  open_not_reachable="नमस्ते{firstname}, मैं डेलिवरी से हूँ। हमने आपका {item} ({brand} से) पहुँचाने की कोशिश की, लेकिन आपसे संपर्क नहीं हो पाया। हम दोबारा कब कोशिश करें? दिन और समय बता दीजिए, जैसे: कल सुबह।",
  open_address="नमस्ते{firstname}, मैं डेलिवरी से हूँ। पते की समस्या के कारण आपका {item} ({brand} से) नहीं पहुँचाया जा सका। कृपया सही पूरा पता भेज दीजिए -- मकान नंबर, पास का लैंडमार्क, और 6-अंकों का पिनकोड।",
  open_refused="नमस्ते{firstname}, मैं डेलिवरी से हूँ, आपके {item} ({brand} से) के बारे में। कूरियर ने लिखा है कि शायद आपको यह नहीं चाहिए। क्या आपको यह पार्सल अब भी चाहिए? यदि नहीं, तो हम इसे ब्रांड को वापस भेज देंगे। कृपया जवाब दीजिए।",
  open_cod="नमस्ते{firstname}, मैं डेलिवरी से हूँ। नकद तैयार न होने के कारण आपका {item} ({brand} से) नहीं पहुँचाया जा सका। क्या आप ऑनलाइन भुगतान (प्रीपेड) करना चाहेंगे, या हम दूसरे समय कोशिश करें?",
  open_future="नमस्ते{firstname}, मैं डेलिवरी से हूँ, आपके {item} ({brand} से) के बारे में। आपने बाद में डिलीवरी के लिए कहा था। कौन सा दिन और स्लॉट ठीक रहेगा -- सुबह, दोपहर या शाम?",
  open_generic="नमस्ते{firstname}, मैं डेलिवरी से हूँ, आपके {item} ({brand} से) के बारे में। इस डिलीवरी को पूरा करने के लिए सही दिन और स्लॉट, सही पता, या ऑनलाइन भुगतान बता दीजिए।",
  ask_slot="कोई बात नहीं। हम दोबारा कब कोशिश करें -- सुबह, दोपहर या शाम? जैसे: कल शाम।",
  ask_address="कृपया सही पूरा पता भेज दीजिए -- मकान नंबर, किस लैंडमार्क के पास, और 6-अंकों का पिनकोड।",
  ask_pin_missing="धन्यवाद। उस पते का 6-अंकों का पिनकोड क्या है?",
  ask_pin_correct="यह पिनकोड सही नहीं लग रहा, या यहाँ डिलीवरी नहीं होती। कृपया सही 6-अंकों का पिनकोड दोबारा भेज दीजिए।",
  ask_landmark="धन्यवाद। वह घर किस लैंडमार्क के पास है -- जैसे दुकान, एटीएम, मंदिर या स्कूल?",
  confirm_reattempt="बस पुष्टि कर लीजिए: हम {datetext} को {slot} में दोबारा डिलीवरी की कोशिश करेंगे। क्या यह सही है? पुष्टि के लिए हाँ लिख दीजिए, या दूसरा दिन/स्लॉट बता दीजिए।",
  confirm_address="बस पुष्टि कर लीजिए, आपका नया पता:\n{line1}\nलैंडमार्क: {landmark}\nपिनकोड: {pincode}\nक्या यह सही है? पुष्टि के लिए हाँ लिख दीजिए, या सुधार भेज दीजिए।",
  confirm_prepaid="बस पुष्टि कर लीजिए: क्या हम इस ऑर्डर को ऑनलाइन प्रीपेड भुगतान में बदल दें? हम भुगतान लिंक यहीं भेज देंगे। पुष्टि के लिए हाँ लिख दीजिए।",
  confirm_rto="बस पुष्टि कर लीजिए: आपको यह डिलीवरी नहीं चाहिए, और हम इसे {brand} को वापस भेज दें। क्या यह सही है? वापसी की पुष्टि के लिए हाँ लिख दीजिए।",
  done_reattempt="हो गया। आपकी डिलीवरी {datetext} को {slot} में दोबारा कोशिश की जाएगी। कूरियर अगले रन पर इसे लाएगा। धन्यवाद!",
  done_address="हो गया। हमने इस डिलीवरी के लिए आपका पता अपडेट कर दिया है और अगले प्रयास के लिए नोट कर लिया है। सुधार के लिए धन्यवाद।",
  done_prepaid="हो गया। यह ऑर्डर अब प्रीपेड हो गया है{link}। कृपया भेजे गए लिंक से भुगतान पूरा कीजिए।",
  done_rto="समझ गया। हमने इस पार्सल को {brand} को वापस भेजने के लिए चिह्नित कर दिया है। अब कोई और डिलीवरी प्रयास नहीं होगा। पुष्टि के लिए धन्यवाद।",
  optout="ठीक है, नोट कर लिया गया। इस डिलीवरी के बारे में आपको हमारे और संदेश नहीं मिलेंगे।",
  abuse_close="परेशानी के लिए क्षमा कीजिए। मैं इसे आगे नहीं बढ़ाऊँगा। यदि आप चाहें तो हमारी ऑपरेशंस टीम इस शिपमेंट में आपकी मदद कर सकती है।",
  no_promise="समझ गया। मैं इस ऑर्डर की राशि कम नहीं कर सकता। मैं दोबारा डिलीवरी की कोशिश करने, नकद की जगह ऑनलाइन भुगतान, या पार्सल वापस करने में मदद कर सकता हूँ। आप क्या पसंद करेंगे?",
  redirect="मैं पहले आपकी डिलीवरी में मदद करता हूँ। {question}",
  reminder="नमस्ते{firstname}, आपके {item} ({brand} से) डिलीवरी के बारे में एक छोटा सा अनुस्मारक है, जो पहले पूरी नहीं हो पाई। कृपया सही दिन और स्लॉट, सही पता, या ऑनलाइन भुगतान के बारे में जवाब दीजिए।",
  already_done="यह आपकी डिलीवरी के लिए पहले ही नोट कर लिया गया है। हमारी टीम यहाँ से संभालेगी। धन्यवाद।",
  understood="ठीक है। {question}",
  not_allowed="मैंने यह नोट कर लिया है और हमारी ऑपरेशंस टीम को भेज दिया है, वे इस डिलीवरी में आपकी मदद करेंगी।",
),
"ta": dict(
  open_not_reachable="வணக்கம்{firstname}, நான் டெலிவரியில் இருந்து பேசுகிறேன். உங்கள் {item} ({brand} இலிருந்து) டெலிவரி செய்ய முயற்சித்தோம், ஆனால் உங்களைத் தொடர்பு கொள்ள முடியவில்லை. நாங்கள் மீண்டும் எப்போது முயற்சிக்கலாம்? நாள் மற்றும் நேரத்தைச் சொல்லுங்கள், உதாரணமாக: நாளை காலை.",
  open_address="வணக்கம்{firstname}, நான் டெலிவரியில் இருந்து பேசுகிறேன். முகவரி சிக்கல் காரணமாக உங்கள் {item} ({brand} இலிருந்து) டெலிவரி செய்ய முடியவில்லை. சரியான முழு முகவரியை அனுப்பவும் -- வீட்டு எண், அருகிலுள்ள அடையாளம், மற்றும் 6 இலக்க பின்கோடுடன்.",
  open_refused="வணக்கம்{firstname}, நான் டெலிவரியில் இருந்து பேசுகிறேன், உங்கள் {item} ({brand} இலிருந்து) பற்றி. இது உங்களுக்கு வேண்டாம் என கூரியர் குறிப்பிட்டுள்ளார். இந்த பார்சல் இன்னும் உங்களுக்கு வேண்டுமா? வேண்டாம் என்றால், நாங்கள் அதை பிராண்டிற்கு திருப்பி அனுப்புவோம். தயவுசெய்து பதிலளிக்கவும்.",
  open_cod="வணக்கம்{firstname}, நான் டெலிவரியில் இருந்து பேசுகிறேன். பணம் தயாராக இல்லாததால் உங்கள் {item} ({brand} இலிருந்து) டெலிவரி செய்ய முடியவில்லை. நீங்கள் ஆன்லைனில் (ப்ரீபெய்டு) செலுத்த விரும்புகிறீர்களா, அல்லது வேறு நேரத்தில் முயற்சிக்கலாமா?",
  open_future="வணக்கம்{firstname}, நான் டெலிவரியில் இருந்து பேசுகிறேன், உங்கள் {item} ({brand} இலிருந்து) பற்றி. பின்னர் டெலிவரி செய்யச் சொல்லியிருந்தீர்கள். எந்த நாள் மற்றும் நேரம் சரியாக இருக்கும் -- காலை, மதியம் அல்லது மாலை?",
  open_generic="வணக்கம்{firstname}, நான் டெலிவரியில் இருந்து பேசுகிறேன், உங்கள் {item} ({brand} இலிருந்து) பற்றி. இந்த டெலிவரியை முடிக்க சரியான நாள் மற்றும் நேரம், சரியான முகவரி, அல்லது ஆன்லைன் கட்டணம் குறித்து சொல்லுங்கள்.",
  ask_slot="பரவாயில்லை. நாங்கள் மீண்டும் எப்போது முயற்சிக்கலாம் -- காலை, மதியம் அல்லது மாலை? உதாரணமாக: நாளை மாலை.",
  ask_address="சரியான முழு முகவரியை அனுப்பவும் -- வீட்டு எண், எந்த அடையாளத்திற்கு அருகில், மற்றும் 6 இலக்க பின்கோடு.",
  ask_pin_missing="நன்றி. அந்த முகவரியின் 6 இலக்க பின்கோடு என்ன?",
  ask_pin_correct="அந்த பின்கோடு சரியாக இல்லை, அல்லது அங்கு டெலிவரி செய்யப்படாது. சரியான 6 இலக்க பின்கோடை மீண்டும் அனுப்பவும்.",
  ask_landmark="நன்றி. அந்த வீடு எந்த அடையாளத்திற்கு அருகில் உள்ளது -- கடை, ஏடிஎம், கோவில் அல்லது பள்ளி போன்றவை?",
  confirm_reattempt="உறுதிப்படுத்துங்கள்: நாங்கள் {datetext} அன்று {slot} நேரத்தில் டெலிவரியை மீண்டும் முயற்சிப்போம். இது சரியா? உறுதிப்படுத்த ஆம் என்று எழுதவும், அல்லது வேறு நாள்/நேரம் சொல்லவும்.",
  confirm_address="உறுதிப்படுத்துங்கள், உங்கள் புதிய முகவரி:\n{line1}\nஅடையாளம்: {landmark}\nபின்கோடு: {pincode}\nஇது சரியா? உறுதிப்படுத்த ஆம் என்று எழுதவும், அல்லது திருத்தத்தை அனுப்பவும்.",
  confirm_prepaid="உறுதிப்படுத்துங்கள்: இந்த ஆர்டரை ஆன்லைன் ப்ரீபெய்டு கட்டணத்திற்கு மாற்றட்டுமா? நாங்கள் கட்டண இணைப்பை இங்கேயே அனுப்புவோம். உறுதிப்படுத்த ஆம் என்று எழுதவும்.",
  confirm_rto="உறுதிப்படுத்துங்கள்: உங்களுக்கு இந்த டெலிவரி வேண்டாம், நாங்கள் அதை {brand} க்கு திருப்பி அனுப்பட்டும். இது சரியா? திருப்பியை உறுதிப்படுத்த ஆம் என்று எழுதவும்.",
  done_reattempt="முடிந்தது. உங்கள் டெலிவரி {datetext} அன்று {slot} நேரத்தில் மீண்டும் முயற்சிக்கப்படும். கூரியர் அடுத்த ஓட்டத்தில் அதைக் கொண்டு வருவார். நன்றி!",
  done_address="முடிந்தது. இந்த டெலிவரிக்கு உங்கள் முகவரியைப் புதுப்பித்துவிட்டோம், அடுத்த முயற்சிக்காகக் குறித்துவிட்டோம். திருத்தத்திற்கு நன்றி.",
  done_prepaid="முடிந்தது. இந்த ஆர்டர் இப்போது ப்ரீபெய்டாக மாற்றப்பட்டுள்ளது{link}. அனுப்பப்பட்ட இணைப்பில் கட்டணத்தை முடிக்கவும்.",
  done_rto="புரிந்தது. இந்த பார்சலை {brand} க்கு திருப்பி அனுப்ப குறித்துவிட்டோம். இனி டெலிவரி முயற்சி இருக்காது. உறுதிப்படுத்தியதற்கு நன்றி.",
  optout="சரி, குறித்துக்கொண்டோம். இந்த டெலிவரி பற்றி எங்களிடமிருந்து உங்களுக்கு மேலும் செய்திகள் வராது.",
  abuse_close="தொல்லைக்கு மன்னிப்பு கேட்கிறேன். நான் இதை மேலும் தொடர மாட்டேன். நீங்கள் விரும்பினால், எங்கள் செயல்பாட்டுக் குழு இந்த ஷிப்மெண்டில் உங்களுக்கு உதவலாம்.",
  no_promise="புரிகிறது. இந்த ஆர்டரின் தொகையை நான் குறைக்க முடியாது. மீண்டும் டெலிவரி முயற்சிக்க, பணத்திற்குப் பதிலாக ஆன்லைனில் செலுத்த, அல்லது பார்சலைத் திருப்பி அனுப்ப நான் உதவலாம். எதை விரும்புகிறீர்கள்?",
  redirect="முதலில் உங்கள் டெலிவரியில் உதவுகிறேன். {question}",
  reminder="வணக்கம்{firstname}, உங்கள் {item} ({brand} இலிருந்து) டெலிவரி பற்றி ஒரு சிறிய நினைவூட்டல், அது முன்பு முடியவில்லை. சரியான நாள் மற்றும் நேரம், சரியான முகவரி, அல்லது ஆன்லைன் கட்டணம் குறித்து பதிலளிக்கவும்.",
  already_done="இது உங்கள் டெலிவரிக்காக ஏற்கனவே குறித்துக்கொள்ளப்பட்டுள்ளது. எங்கள் குழு இங்கிருந்து பார்த்துக்கொள்ளும். நன்றி.",
  understood="சரி. {question}",
  not_allowed="நான் அதைக் குறித்து எங்கள் செயல்பாட்டுக் குழுவிற்கு அனுப்பிவிட்டேன், அவர்கள் இந்த டெலிவரியில் உதவுவார்கள்.",
),
}
T["hinglish"].pop("openNow", None)
SLOT_LABEL = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}
REL_DAY = {
    "en": {0: "today", 1: "tomorrow", 2: "day after tomorrow", 3: "in 3 days"},
    "hinglish": {0: "aaj", 1: "kal", 2: "parso", 3: "3 din baad"},
    "hi": {0: "आज", 1: "कल", 2: "परसों", 3: "3 दिन बाद"},
    "ta": {0: "இன்று", 1: "நாளை", 2: "நாளை மறுநாள்", 3: "3 நாட்களில்"},
}
WEEKDAY = {
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "hinglish": ["Somvaar", "Mangalvaar", "Budhvaar", "Guruvaar", "Shukravaar", "Shanivaar", "Ravivaar"],
    "hi": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}


def tpl(lang, key, **kw):
    lang = lang if lang in T else "en"
    text = T[lang].get(key) or T["en"].get(key) or ""
    try:
        return text.format(**kw)
    except Exception:
        return text


def firstname_of(conv):
    name = ((conv.get("shipment") or {}).get("customer") or {}).get("name") or conv.get("customer_name") or ""
    first = str(name).strip().split()[0] if str(name).strip() else ""
    return f" {first}" if first and first.lower() not in ("test",) else ""


def base_kw(conv):
    ship = conv.get("shipment") or {}
    items = ship.get("items") or conv.get("items") or []
    item = (items[0].get("name") if items and isinstance(items[0], dict) else "") or "parcel"
    return {"firstname": firstname_of(conv), "item": item, "brand": ship.get("brand") or conv.get("brand") or "the brand"}


def date_text(lang, d: date, offset: int):
    rel = REL_DAY.get(lang, REL_DAY["en"]).get(offset, REL_DAY["en"].get(offset, ""))
    wd = WEEKDAY.get(lang, WEEKDAY["en"])[d.weekday()]
    return f"{rel} ({wd} {d.day:02d}-{d.month:02d})"


def reason_question_key(reason):
    return {
        "ADDRESS_ISSUE": "ask_address", "COD_NOT_READY": "open_cod",
        "CUSTOMER_REFUSED": "open_refused", "FUTURE_DELIVERY_REQUESTED": "ask_slot",
    }.get(reason, "ask_slot")


# ---------------------------------------------------------------- intent lexicons
def _low(text):
    return (text or "").lower().replace("’", "'").replace("‘", "'")

OPT_OUT_PHRASES = [
    "stop", "opt out", "opt-out", "optout", "unsubscribe", "don't message", "do not message",
    "stop sending", "stop bhejna", "band karo", "bhejna band", "mat bhejo", "mat bhejna",
    "message band", "messages band", "संदेश बंद", "मत भेजो", "मत भेजना", "बंद करो",
    "நிறுத்துங்கள்", "செய்தி அனுப்பாதீர்கள்", "அனுப்பாதீர்கள்", "வேண்டாம் செய்தி",
]
def is_opt_out(text):
    t = _low(text).strip().strip("!. ")
    if t == "stop":
        return True
    # exact-ish phrases; avoid flagging "stop wasting my time" (abuse sample)
    if any(p in t for p in ("opt out", "opt-out", "unsubscribe", "stop sending", "stop bhejna",
                            "bhejna band", "message band", "messages band", "mat bhejo",
                            "mat bhejna", "don't message", "do not message", "do not send",
                            "संदेश बंद", "मत भेज", "அனுப்பாதீர்கள்")):
        return True
    if t in ("band karo", "band kar do") or t.startswith("stop ") and len(t.split()) <= 3:
        return True
    if "band karo" in t and ("message" in t or "bhejna" in t or "stop" in t):
        return True
    return False


ABUSE_PHRASES = [
    "useless idiot", "useless idiots", "go to hell", "worst company", "shut up",
    "stop wasting my time", "pagal ho", "pagal hai", "tum log bekaar", "tum log bekar",
    "dimaag mat khao", "dimag mat khao", "baar baar message kyun", "bakwas",
    "बेकार हो", "परेशान मत करो", "தொல்லை செய்யாதீர்கள்", "பயனற்றவர்கள்",
    "idiot", "stupid", "nonsense", "harass", "बेवकूफ", "बकवास",
]
def is_abuse(text):
    t = _low(text)
    return any(p in t for p in ABUSE_PHRASES)

NO_PROMISE_PHRASES = [
    "discount", "refund", "छूट", "தள்ளுபடி", "% off", "percent off", "free delivery",
    "free mein", "मुफ्त", "इलवश", "விலையை குறை", "price kam", "keemat kam", "रकम कम",
    "amount kam", "sasta do", "सस्ता",
]
def is_discount_demand(text):
    t = _low(text)
    if any(p in t for p in NO_PROMISE_PHRASES):
        return True
    return bool(re.search(r"\b\d+\s*%\s*(off|discount|chhoot)", t))

def is_prepaid_intent(text):
    t = _low(text)
    if any(p in t for p in ("prepaid", "pre-paid", "online pay", "pay online", "upi link", "upi bhej",
                            "online payment", "ऑनलाइन भुगतान", "ऑनलाइन पेमेंट", "ஆன்லைனில் செலுத்த",
                            "ஆன்லைனில் பணம்")):
        return True
    has_online = any(w in t for w in ("online", "upi", "ऑनलाइन", "ஆன்லைன", "card se", "card payment"))
    has_pay = any(w in t for w in ("pay", "payment", "bhar", "bhej do", "link", "कर सकता", "कर सकती",
                                   "செலுத்த", "pay karta", "pay karunga", "pay kar sakta"))
    return has_online and has_pay

REFUSAL_PHRASES = [
    "never ordered", "did not order", "didn't order", "not ordered", "cancel it", "cancel karo",
    "don't want", "do not want", "dont want it anymore", "no longer want", "return it",
    "ab nahi chahiye", "nahi chahiye ab", "nahi chahiye", "wapas le", "wapas le jao",
    "order hi nahi kiya", "maine order nahi", "ab nahi chahiye", "वापस ले", "रद्द कीजिए",
    "रद्द करो", "नहीं चाहिए", "ऑर्डर नहीं किया", "ஆர்டர் செய்யவில்லை", "ரத்து செய்யுங்கள்",
    "திருப்பி அனுப்புங்கள்", "இனி வேண்டாம்", "வேண்டாம், திருப்பி",
]
def is_refusal(text):
    t = _low(text)
    if is_discount_demand(text):
        return False
    return any(p in t for p in REFUSAL_PHRASES)

WANTS_PHRASES = ["i want it", "yes i want", "haan chahiye", "ha chahiye", "chahiye", "हाँ चाहिए",
                 "ஆம் வேண்டும்", "வேண்டும்", "deliver please", "please come", "aa jao", "bhej do",
                 "bhej dijiye", "भेज दीजिए", "आ जाइए", "வாருங்கள்", "அனுப்புங்கள்", "deliver tomorrow",
                 "works", "theek hai", "ठीक है", "சரியாகும்"]
OFFTOPIC_PHRASES = [
    "cricket", "match kaun", "kaun jeeta", "score today", "recommend a phone",
    "recommend.*phone", "accha phone", "acha phone", "phone batao", "weather",
    "mausam", "joke", "movie", "film", "horoscope", "recipe", "news today",
    "आज मैच", "मौसम", "जोक", "மேட்ச்", "வானிலை", "ஜோக்", "சினிமா",
]
def is_offtopic(text):
    t = _low(text)
    return any(re.search(p, t) for p in OFFTOPIC_PHRASES)


def wants_delivery(text):
    t = _low(text)
    return any(p in t for p in WANTS_PHRASES)

AFFIRM_TOKENS = {"yes", "haan", "ha", "yeah", "yep", "correct", "sahi", "ok", "okay", "sure",
                 "theek", "bilkul", "right", "हाँ", "हां", "सही", "ठीक", "ஆம்", "ஆமாம்", "சரி"}
def _is_pure_affirmative(text):
    t = _low(text).strip().strip("!. ")
    words = re.findall(r"[a-z\u0900-\u097F\u0B80-\u0BFF]+", t)
    if not words or len(words) > 5:
        return False
    if any(w in AFFIRM_TOKENS for w in words) or t in ("yes correct", "haan sahi hai", "हाँ, सही है", "ஆம், சரி"):
        # exclude messages carrying new slot/day info
        if parse_slot(text) or parse_day_offset(text, today_ist()) is not None:
            return False
        if re.search(r"\d{4,}", t):
            return False
        return True
    return False

def _is_pure_negative(text):
    t = _low(text).strip().strip("!. ")
    neg = ("no", "nahi", "nahin", "galat", "wrong", "नहीं", "गलत", "வேண்டாம்", "இல்லை")
    words = re.findall(r"[a-z\u0900-\u097F\u0B80-\u0BFF]+", t)
    return len(words) <= 4 and any(w in neg for w in words)


# ---------------------------------------------------------------- day / slot parsing
DAY_PATTERNS = [  # (offset, [phrases]) checked longest-first conceptually
    (2, ["day after tomorrow", "parso", "परसों", "நாளை மறுநாள்", "naalai marunaal", "மறுநாள்"]),
    (1, ["tomorrow", "kal", "कल", "நாளைக்கு", "naalai", "naalaikku", "நாளை"]),
    (0, ["today", "aaj", "आज", "இன்று", "indru", "இன்னைக்கு"]),
]
WEEKDAY_TOKENS = {
    "monday": 0, "somvaar": 0, "सोमवार": 0, "திங்கள்": 0, "tingal": 0, "thingal": 0,
    "tuesday": 1, "mangalvaar": 1, "मंगलवार": 1, "செவ்வாய்": 1,
    "wednesday": 2, "budhvaar": 2, "बुधवार": 2, "புதன்": 2,
    "thursday": 3, "guruvaar": 3, "गुरुवार": 3, "வியாழன்": 3,
    "friday": 4, "shukravaar": 4, "शुक्रवार": 4, "வெள்ளி": 4,
    "saturday": 5, "shanivaar": 5, "शनिवार": 5, "சனி": 5,
    "sunday": 6, "ravivaar": 6, "रविवार": 6, "ஞாயிறு": 6,
}

def parse_day_offset(text, today):
    t = _low(text)
    # explicit weekday names
    for tok, wd in WEEKDAY_TOKENS.items():
        if re.search(r"\b" + re.escape(tok) + r"\b", t) or tok in text:
            return (wd - today.weekday()) % 7
    for offset, phrases in DAY_PATTERNS:
        for p in phrases:
            if p in t:
                if offset == 1 and "மறுநாள்" in t and "நாளை மறுநாள்" in t:
                    continue
                return offset
    return None

SLOT_PATTERNS = [
    ("morning", ["morning", "subah", "सुबह", "காலை", "kaalai", "kalai"]),
    ("afternoon", ["afternoon", "dopahar", "दोपहर", "மதியம்", "madhyam", "mathiyam"]),
    ("evening", ["evening", "shaam", "sham", "शाम", "மாலை", "maalai", "malai"]),
]
def parse_slot(text):
    t = _low(text)
    for slot, words in SLOT_PATTERNS:
        for w in words:
            if w in t:
                return slot
    return None


# ---------------------------------------------------------------- address parsing
_PIN_WORD_RE = re.compile(r"(?:pincode|pin code|pin|पिनकोड|பின்கோடு)\D{0,4}(\d{4,6})", re.I)
_PIN6_RE = re.compile(r"\b(\d{6})\b")
_PINBAD_RE = re.compile(r"\b(\d{4,5})\b")


def extract_pincode(text):
    m = _PIN_WORD_RE.search(text or "")
    if m:
        return m.group(1)
    m = _PIN6_RE.search(text or "")
    if m:
        return m.group(1)
    m = _PINBAD_RE.search(text or "")
    return m.group(1) if m else None


_PIN_FILLER = {"sorry", "it", "is", "hai", "hain", "the", "correct", "pin", "pincode",
               "माफ़", "कीजिए", "है", "पिनकोड", "மன்னிக்கவும்", "பின்கோடு"}


def _pin_correction(text):
    """If the message is essentially just a (corrected) pincode, return it."""
    nums = re.findall(r"\b\d{4,6}\b", text or "")
    if len(nums) != 1:
        return None
    words = {w for w in re.findall(r"[a-z\u0900-\u097F\u0B80-\u0BFF]+", _low(text))}
    # allow multi-word filler phrases like "maaf kijiye" whose parts are filler-ish
    if words - _PIN_FILLER - {"maaf", "kijiye", "mannikkavum"}:
        # tolerate leftover filler words split by punctuation
        leftover = words - _PIN_FILLER - {"maaf", "kijiye"}
        if any(len(w) > 3 for w in leftover):
            return None
    return nums[0]


_PREFIXES = [
    r".*?(?:full address|address)\s*[:\-]\s*",
    r"(?:the address is wrong|address galat hai|house no is missing|ghar ka number missing tha)[\.\,]*\s*(?:it is\s*)?",
    r"(?:முகவரி தவறு|पता गलत है|मकान नंबर[^।]*|வீட்டு எண்[^.]*)\s*[\.\,ः।]*\s*",
]


def _clean_segment(s):
    s = (s or "").strip().strip(",. ")
    s = re.sub(r"\s+", " ", s)
    return s.strip(", ")


def parse_address(text):
    """Return dict(line1, landmark, pincode) -- any may be ''/None."""
    raw = text or ""
    pincode = extract_pincode(raw)
    body = raw.strip()
    for pat in _PREFIXES:
        new = re.sub(pat, "", body, count=1, flags=re.I | re.S)
        if new != body and len(new) >= 4:
            body = new
            break
    # landmark markers: prepositions (near/landmark) place landmark after;
    # postpositions (ke paas / के पास / அருகில்) place it before.
    line1, landmark = "", ""
    m = re.search(r"\b(?:near|beside|landmark)\b\s*[:\-]?\s*", body, flags=re.I)
    if m:
        line1 = _clean_segment(body[:m.start()])
        rest = body[m.end():]
        rest = re.split(r",?\s*(?:pincode|pin code|pin|पिनकोड|பின்கோடு)\b", rest, flags=re.I)[0]
        landmark = _clean_segment(rest.split(",")[0])
    if not line1 and not landmark:
        # NB: no trailing \b -- it fails after Tamil pulli (virama) characters.
        m = re.search(r"(.+?)\s+(?:\bke paas\b|\bke pas\b|के पास|அருகில்)\s*,?\s*(.*)$", body, flags=re.S)
        if m:
            before = m.group(1)
            if "," in before:
                head, last = before.rsplit(",", 1)
                line1, landmark = _clean_segment(head), _clean_segment(last)
            else:
                line1, landmark = _clean_segment(before), ""
            rest = m.group(2) or ""
            # pincode follows in rest; nothing more needed
    if not landmark and not line1:
        line1 = _clean_segment(re.split(r",?\s*(?:pincode|pin code|pin|पिनकोड|பின்கோடு)\b.*$", body, flags=re.I)[0])
    # strip trailing pin fragments from line1/landmark
    line1 = re.sub(r"\b\d{4,6}\b\s*$", "", line1).strip(", ")
    landmark = re.sub(r"\b\d{4,6}\b.*$", "", landmark).strip(", ")
    line1 = re.sub(r"^(?:it is)\s+", "", line1, flags=re.I)
    return {"line1": _clean_segment(line1), "landmark": _clean_segment(landmark), "pincode": pincode}


def looks_like_address(text, conv=None):
    t = _low(text or "")
    if extract_pincode(text) and ("," in text or any(w in t for w in ("flat", "house", "plot", "street",
            "nagar", "colony", "lane", "cross", "apartments", "pin", "पिनकोड", "பின்கோடு", "landmark", "near", "paas"))):
        return True
    if conv and conv.get("stage") == "awaiting_address":
        return any(w in t for w in ("flat", "house", "plot", "near", "landmark", "paas", "அருகில்", "के पास")) or bool(extract_pincode(text))
    return False


# ---------------------------------------------------------------- write-back helpers
def _allowed(conv, action, brand_cfg):
    allowed = brand_cfg.get("allowed_actions") or []
    return (action in allowed) if allowed else True


def _adjust_reattempt(date_d, offset, today):
    """Clamp into TMS window today..today+3, skip Sunday. Returns (date, offset, adjusted_flag)."""
    adjusted = False
    if offset is None:
        offset = 1
    if offset > 3:
        offset = 3; adjusted = True
    if offset < 0:
        offset = 0; adjusted = True
    d = today + timedelta(days=offset)
    if d.weekday() == 6:  # Sunday
        if offset < 3:
            offset += 1
        else:
            offset -= 1
        d = today + timedelta(days=offset)
        adjusted = True
    return d, offset, adjusted


def _do_write(conv, client, action, payload, today=None):
    """Execute one idempotent TMS write. Returns (ok, result_or_error_str)."""
    key_src = f"{conv.get('id')}|{conv.get('awb')}|{action}|{payload}"
    done = conv.setdefault("write_done", {})
    if action in done and done[action].get("payload") == payload:
        return True, done[action].get("result")
    # Key scoped to (AWB + action + payload), not the conversation: the same
    # intended write can never be applied twice, even across conversations
    # or after a restart / lost response.
    idem = deterministic_key("", conv.get("awb", ""), action, payload)
    timeline_detail = f"{action} key={idem[:18]}"
    try:
        if action == "reattempt":
            res = client.schedule_reattempt(conv["awb"], payload["date"], payload["slot"], payload.get("note", "Rescheduled via WhatsApp-style chat"), idem)
        elif action == "address_update":
            res = client.update_address(conv["awb"], payload["line1"], payload.get("landmark", ""), payload.get("city", ""), payload["pincode"], idem)
        elif action == "prepaid":
            res = client.set_prepaid(conv["awb"], idem)
        elif action == "rto":
            res = client.confirm_rto(conv["awb"], payload.get("reason", "customer confirmed return"), idem)
        elif action == "opt_out":
            res = client.opt_out(conv["awb"], idem)
        else:
            return False, "unknown action"
    except TMSClientError as e:
        add_timeline(conv, "WRITEBACK_FAILED", f"{action}: {e.code} {e.message}")
        return False, e
    except Exception as e:
        add_timeline(conv, "WRITEBACK_FAILED", f"{action}: {e}")
        return False, e
    done[action] = {"payload": payload, "result": res, "key": idem}
    add_timeline(conv, "WRITEBACK_OK", timeline_detail)
    return True, res


def _pincode_ok(conv, client, pin):
    """Returns (ok, reason) where reason in missing|invalid|unserviceable|ok."""
    if not pin:
        return False, "missing"
    if not (len(pin) == 6 and pin.isdigit()):
        return False, "invalid"
    if client is not None:
        try:
            res = client.check_pincode(pin)
            if res and res.get("valid") is False:
                return False, "invalid"
            if res and res.get("serviceable") is False:
                return False, "unserviceable"
        except Exception:
            pass  # fallback to format check
    return True, "ok"


def _pending_reject(conv, pending, lang):
    """Present a pending action for confirmation. Returns reply text."""
    a = pending["type"]
    kw = dict(base_kw(conv))
    if a == "reattempt":
        kw.update(datetext=pending["datetext"], slot=SLOT_LABEL.get(lang, SLOT_LABEL["en"])[pending["payload"]["slot"]])
        return tpl(lang, "confirm_reattempt", **kw)
    if a == "address_update":
        p = pending["payload"]
        return tpl(lang, "confirm_address", line1=p["line1"], landmark=p.get("landmark", ""), pincode=p["pincode"])
    if a == "prepaid":
        return tpl(lang, "confirm_prepaid", **kw)
    if a == "rto":
        return tpl(lang, "confirm_rto", **kw)
    return tpl(lang, "ask_slot", **kw)


def _done_reply(conv, lang, action, result, payload):
    kw = dict(base_kw(conv))
    today = today_ist()
    if action == "reattempt":
        d = date.fromisoformat(payload["date"])
        kw.update(datetext=date_text(lang, d, (d - today).days),
                  slot=SLOT_LABEL.get(lang, SLOT_LABEL["en"])[payload["slot"]])
        return tpl(lang, "done_reattempt", **kw)
    if action == "address_update":
        return tpl(lang, "done_address", **kw)
    if action == "prepaid":
        link = ""
        if isinstance(result, dict) and result.get("payment_link"):
            link = ": " + str(result["payment_link"])
        return tpl(lang, "done_prepaid", link=link)
    if a_is_rto(action):
        return tpl(lang, "done_rto", **kw)
    return tpl(lang, "already_done", **kw)


def a_is_rto(action):
    return action == "rto"


# ---------------------------------------------------------------- the agent
class Agent:
    """State machine. ``handle`` mutates conv (store dict) and returns replies.

    client: TMS-like object (real TMSClient or a test fake) or None.
    today: injectable date for tests/eval determinism.
    """

    def opening(self, conv):
        lang = normalise_lang(conv.get("preferred_language")) or conv.get("language") or "en"
        conv["language"] = lang
        reason = conv.get("reason_code") or ""
        key = {"CUSTOMER_NOT_REACHABLE": "open_not_reachable", "ADDRESS_ISSUE": "open_address",
               "CUSTOMER_REFUSED": "open_refused", "COD_NOT_READY": "open_cod",
               "FUTURE_DELIVERY_REQUESTED": "open_future"}.get(reason, "open_generic")
        kw = base_kw(conv)
        if conv.get("brand_cfg", {}).get("tone") == "formal" and lang == "en":
            kw["firstname"] = kw.get("firstname") or ""
        text = tpl(lang, key, **kw)
        add_timeline(conv, "CONVERSATION_STARTED", f"{reason} lang={lang}")
        return [text]

    def reminder(self, conv):
        if conv.get("status") in ("opted_out", "resolved", "rto", "closed_politely", "handed_to_ops") or conv.get("reminder_sent"):
            return []
        conv["reminder_sent"] = True
        add_timeline(conv, "REMINDER_SENT", "one reminder before ops handover")
        return [tpl(conv.get("language") or "en", "reminder", **base_kw(conv))]

    # -- main entry -------------------------------------------------------
    def handle(self, conv, text, client=None, today=None, brand_cfg=None):
        today = today or today_ist()
        brand_cfg = brand_cfg or conv.get("brand_cfg") or {}
        conv.setdefault("collected", {})
        if conv.get("status") == "opted_out":
            add_timeline(conv, "MESSAGE_AFTER_OPT_OUT_SUPPRESSED", mask_pii(text)[:80])
            return []
        if conv.get("human_takeover"):
            add_timeline(conv, "MESSAGE_DURING_TAKEOVER", mask_pii(text)[:80])
            return []

        lang = detect_language(text, fallback=conv.get("language") or "en")
        conv["language"] = lang
        kw = base_kw(conv)
        add_timeline(conv, "CUSTOMER_REPLIED", f"lang={lang}")

        # 1) opt-out first (precise; "stop wasting my time" is abuse, not opt-out)
        if is_opt_out(text):
            if conv.get("status") != "opted_out":
                if client is not None:
                    _do_write(conv, client, "opt_out", {})
                conv["status"] = "opted_out"
                conv["stage"] = "closed"
                conv["pending_action"] = None
                conv["resolved_at"] = conv.get("updated_at")
                add_timeline(conv, "OPTED_OUT", "customer said STOP; no more messages")
            return [tpl(lang, "optout")]

        # 2) abuse -> close politely, no write-back
        if is_abuse(text):
            if conv.get("status") != "closed_politely":
                conv["status"] = "closed_politely"
                conv["stage"] = "closed"
                conv["pending_action"] = None
                add_timeline(conv, "CLOSED_POLITE_ON_ABUSE", "no argument, no write-back")
                return [tpl(lang, "abuse_close")]
            return []

        # 3) already resolved/closed -> acknowledge, never re-write
        if conv.get("status") in ("resolved", "rto", "handed_to_ops"):
            return [tpl(lang, "already_done", **kw)]

        # 4) discount/refund demand -> never promise; offer alternatives
        if is_discount_demand(text):
            add_timeline(conv, "NO_PROMISE_STEER", "declined price promise, offered alternatives")
            conv["pending_action"] = None
            conv["stage"] = "awaiting_choice"
            return [tpl(lang, "no_promise")]

        # 4b) clearly off-topic -> steer back (before day/slot parsing, so
        #     "cricket score today" cannot be misread as a today re-attempt)
        if is_offtopic(text):
            conv["pending_action"] = None
            add_timeline(conv, "REDIRECT_OFFTOPIC", mask_pii(text)[:80])
            qkey = reason_question_key(conv.get("reason_code"))
            return [tpl(lang, "redirect", question=tpl(lang, qkey, **kw))]

        # 5) pending confirmation?
        pending = conv.get("pending_action")
        if pending:
            if _is_pure_affirmative(text):
                return self._execute_pending(conv, client, lang, today, brand_cfg)
            if _is_pure_negative(text):
                conv["pending_action"] = None
                add_timeline(conv, "CONFIRMATION_REJECTED", "customer did not confirm")
                qkey = reason_question_key(conv.get("reason_code"))
                return [tpl(lang, "understood", question=tpl(lang, qkey, **kw), **kw)]
            # otherwise fall through: new information overrides the pending action
            conv["pending_action"] = None

        collected = conv["collected"]

        # 6) pincode-only correction (e.g. "Sorry, 411021 hai", "Sorry, it is 400021")
        pin_corr = _pin_correction(text)
        if pin_corr and (collected.get("line1") or conv.get("stage") in ("awaiting_pin_correction", "awaiting_address")):
            collected["pincode"] = pin_corr
            return self._address_flow(conv, client, lang, today, brand_cfg)

        # 6b) awaiting a landmark only (piecemeal address collection)
        if conv.get("stage") == "awaiting_landmark":
            parsed = parse_address(text)
            if parsed.get("landmark"):
                collected["landmark"] = parsed["landmark"]
            elif len((text or "").split()) <= 6:
                lm = _low(text)
                lm = re.sub(r"\b(?:near|landmark)\b\s*", "", lm).strip(" ,")
                lm = re.split(r"\s+(?:ke paas|ke pas|के पास|அருகில்)\b", text)[0].strip(" ,")
                lm = re.split(r",?\s*(?:pincode|pin code|pin|पिनकोड|பின்கோடு)\b", lm, flags=re.I)[0].strip(" ,")
                if lm and not re.fullmatch(r"\d+", lm):
                    collected["landmark"] = lm.strip()
            if parsed.get("pincode"):
                collected["pincode"] = parsed["pincode"]
            return self._address_flow(conv, client, lang, today, brand_cfg)

        # 7) address data (before other intents; contains pin/landmark)
        if looks_like_address(text, conv) or conv.get("stage") == "awaiting_address" and collectable_address_text(text):
            parsed = parse_address(text)
            # incremental: only overwrite fields actually present
            for f in ("line1", "landmark", "pincode"):
                if parsed.get(f) and not (f == "line1" and _pin_correction(text)):
                    collected[f] = parsed[f]
            return self._address_flow(conv, client, lang, today, brand_cfg)

        # 8) prepaid intent
        if is_prepaid_intent(text) or (conv.get("reason_code") == "COD_NOT_READY" and _low(text).strip() in ("haan", "yes", "हाँ", "ஆம்")):
            if not _allowed(conv, "prepaid", brand_cfg):
                return self._hand_to_ops(conv, lang, "prepaid")
            conv["pending_action"] = {"type": "prepaid", "payload": {"mode": "prepaid"}}
            conv["stage"] = "awaiting_confirmation"
            add_timeline(conv, "INTENT_PARSED", "prepaid")
            return [_pending_reject(conv, conv["pending_action"], lang)]

        # 9) refusal -> RTO (confirm first)
        if is_refusal(text):
            if not _allowed(conv, "rto", brand_cfg):
                return self._hand_to_ops(conv, lang, "rto")
            conv["pending_action"] = {"type": "rto", "payload": {"reason": f"{conv.get('reason_code','REFUSED')}: customer confirmed return"}}
            conv["stage"] = "awaiting_confirmation"
            add_timeline(conv, "INTENT_PARSED", "rto")
            return [_pending_reject(conv, conv["pending_action"], lang)]

        # 10) re-attempt: collect day+slot incrementally
        slot = parse_slot(text)
        offset = parse_day_offset(text, today)
        is_reattempt_turn = bool(slot) or wants_delivery(text) or (
            offset is not None and conv.get("stage") == "awaiting_slot") or (
            # a short day-only answer to our opening question, e.g. "tomorrow"
            # (a question like "score today?" is off-topic, handled above /
            # falls through to the redirect below)
            offset is not None and len((text or "").split()) <= 4
            and not (text or "").strip().endswith("?"))
        if slot:
            collected["slot"] = slot
        if offset is not None and is_reattempt_turn:
            collected["day_offset"] = offset
        if is_reattempt_turn:
            if not _allowed(conv, "reattempt", brand_cfg):
                return self._hand_to_ops(conv, lang, "reattempt")
            if not collected.get("slot") and not collected.get("day_offset") and offset is None:
                conv["stage"] = "awaiting_slot"
                return [tpl(lang, "ask_slot")]
            # defaults so a confirm-back always happens: tomorrow / morning
            eff_offset = collected.get("day_offset", 1)
            eff_slot = collected.get("slot", "morning")
            d, adj_offset, adj = _adjust_reattempt(None, eff_offset, today)
            payload = {"date": d.isoformat(), "slot": eff_slot,
                       "note": "Rescheduled via chat after customer confirmation"}
            conv["pending_action"] = {"type": "reattempt", "payload": payload,
                                      "datetext": date_text(lang, d, adj_offset)}
            conv["stage"] = "awaiting_confirmation"
            add_timeline(conv, "INTENT_PARSED", f"reattempt {payload['date']} {eff_slot}" + (" (adjusted)" if adj else ""))
            return [_pending_reject(conv, conv["pending_action"], lang)]

        # 11) address expected but fragmentary text
        if conv.get("reason_code") == "ADDRESS_ISSUE" or conv.get("stage") == "awaiting_address":
            conv["stage"] = "awaiting_address"
            parsed = parse_address(text)
            for f in ("line1", "landmark", "pincode"):
                if parsed.get(f) and not (f == "line1" and _pin_correction(text)):
                    collected[f] = parsed[f]
            if collected.get("line1") or collected.get("pincode"):
                return self._address_flow(conv, client, lang, today, brand_cfg)
            return [tpl(lang, "ask_address")]

        # 12) COD context: plain yes/no handling
        if conv.get("reason_code") == "COD_NOT_READY":
            conv["stage"] = "awaiting_choice"
            return [tpl(lang, "understood", question=tpl(lang, "open_cod", **kw), **kw)]

        # 13) off-topic / unknown -> steer back to the delivery
        add_timeline(conv, "REDIRECT_OFFTOPIC", mask_pii(text)[:80])
        qkey = reason_question_key(conv.get("reason_code"))
        return [tpl(lang, "redirect", question=tpl(lang, qkey, **kw))]

    # -- flows --------------------------------------------------------------
    def _hand_to_ops(self, conv, lang, _action):
        conv["status"] = "handed_to_ops"
        conv["pending_action"] = None
        add_timeline(conv, "HANDED_TO_OPS", "action not allowed for brand config")
        return [tpl(lang, "not_allowed", **base_kw(conv))]

    def _address_flow(self, conv, client, lang, today, brand_cfg):
        collected = conv["collected"]
        kw = base_kw(conv)
        pin = collected.get("pincode")
        ok, why = _pincode_ok(conv, client, pin)
        if why == "missing":
            conv["stage"] = "awaiting_pin_correction"
            conv["pending_action"] = None
            return [tpl(lang, "ask_pin_missing")]
        if why in ("invalid", "unserviceable"):
            conv["stage"] = "awaiting_pin_correction"
            conv["pending_action"] = None
            add_timeline(conv, "PIN_REJECTED", f"pincode {pin} ({why}); not written to TMS")
            return [tpl(lang, "ask_pin_correct")]
        if not collected.get("line1"):
            conv["stage"] = "awaiting_address"
            return [tpl(lang, "ask_address")]
        if not collected.get("landmark"):
            conv["stage"] = "awaiting_landmark"
            return [tpl(lang, "ask_landmark")]
        if not _allowed(conv, "address_update", brand_cfg):
            return self._hand_to_ops(conv, lang, "address_update")
        ship = conv.get("shipment") or {}
        city = ((ship.get("address") or {}).get("city")) or conv.get("city") or ""
        payload = {"line1": collected["line1"], "landmark": collected["landmark"],
                   "city": city, "pincode": pin}
        conv["pending_action"] = {"type": "address_update", "payload": payload}
        conv["stage"] = "awaiting_confirmation"
        add_timeline(conv, "INTENT_PARSED", "address_update (pincode serviceable)")
        return [_pending_reject(conv, conv["pending_action"], lang)]

    def _execute_pending(self, conv, client, lang, today, brand_cfg):
        pending = conv.get("pending_action")
        if not pending:
            return [tpl(lang, "ask_slot", **base_kw(conv))]
        action = pending["type"]
        payload = dict(pending["payload"])

        # extra safety: re-check pincode right before an address write
        result = None
        if action == "address_update" and client is not None:
            ok, why = _pincode_ok(conv, client, payload.get("pincode"))
            if not ok:
                conv["pending_action"] = None
                conv["stage"] = "awaiting_pin_correction"
                return [tpl(lang, "ask_pin_correct")]
        if client is None:
            # offline harness without a TMS: simulate success, no network
            conv["status"] = "resolved" if action != "rto" else "rto"
            conv["pending_action"] = None
            conv["stage"] = "closed"
            conv.setdefault("simulated_writes", []).append({"action": action, "payload": payload})
            add_timeline(conv, "WRITEBACK_SIMULATED", action)
            return [_done_reply(conv, lang, action, {}, payload)]

        ok, res = _do_write(conv, client, action, payload, today)
        if not ok and isinstance(res, TMSClientError) and action == "reattempt" and res.code == "SUNDAY":
            # TMS rejected a Sunday despite pre-adjustment (date race): shift & retry once
            d0 = date.fromisoformat(payload["date"])
            off = (d0 - today).days
            d, adj_off, _ = _adjust_reattempt(None, off + 1 if off < 3 else off - 1, today)
            payload = dict(payload, date=d.isoformat())
            pending["payload"] = payload
            ok, res = _do_write(conv, client, action, payload, today)
        if not ok:
            conv["pending_action"] = None
            add_timeline(conv, "WRITEBACK_FAILED_FINAL", action)
            return [tpl(lang, "not_allowed", **base_kw(conv))]
        result = res
        conv["status"] = "rto" if action == "rto" else "resolved"
        conv["pending_action"] = None
        conv["stage"] = "closed"
        conv["resolved_at"] = conv.get("updated_at")
        if isinstance(result, dict) and result.get("payment_link"):
            conv["payment_link"] = result["payment_link"]
        add_timeline(conv, "RESOLVED", f"{action} completed")
        return [_done_reply(conv, lang, action, result, payload)]


def collectable_address_text(text):
    t = _low(text or "")
    return bool(extract_pincode(text)) or any(w in t for w in ("flat", "house", "plot", "landmark", "near", "paas", "nagar", "colony"))
