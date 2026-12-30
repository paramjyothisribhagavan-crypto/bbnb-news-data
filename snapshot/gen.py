"""BBNB News static snapshot generator.

Calls a running bbnb backend (BASE, default http://127.0.0.1:8001) for every read-only GET the public site
needs and writes the answers as files into OUT (default ./out):
  k/<sha1(canonical key)[:24]>.json   JSON body of one GET (status 200 only)
  b/intro/<lang>/<gender>.mp3         anchor intro sounds
  b/card.jpg                          plain BBNB picture card (used for stories without a publisher photo)
  x/<sha1(lang|link)[:24]>.json       {"expanded_content","title"} for stories whose full text the backend prepared
  index.json                          {"generated": iso, "keys": {canonical: file}, "stats": {...}}
The Cloudflare Worker (worker/worker.mjs) computes the same canonical key, so both sides must agree:
  canonical = path + "?" + "&".join(sorted("k=v") for params not in IGNORE), values URL-decoded.
"""
import asyncio, hashlib, io, json, os, sys, time, urllib.parse
from datetime import datetime, timezone
import httpx

BASE = os.environ.get("BASE", "http://127.0.0.1:8001").rstrip("/")
OUT = os.environ.get("OUT", "out")
CONC = int(os.environ.get("CONC", "8"))
IGNORE = {"v", "prepare", "limit", "_", "t"}
ORIGIN_MARK = "__BBNB_API__"

# State -> its own language (frontend statesConfig.js); Indian states/UTs only
STATES = {"AP": "te", "TS": "te", "TN": "ta", "KA": "kn", "KL": "ml", "DL": "hi", "UP": "hi", "RJ": "hi", "HR": "hi",
          "PB": "pa", "HP": "hi", "UK": "hi", "JK": "ur", "LA": "hi", "MH": "mr", "GJ": "gu", "GA": "hi", "WB": "bn",
          "BR": "hi", "JH": "hi", "OD": "od", "MP": "hi", "CG": "hi", "AS": "as", "AR": "hi", "MN": "hi", "ML": "hi",
          "MZ": "hi", "NL": "hi", "SK": "hi", "TR": "bn", "AN": "hi", "CH": "hi", "DN": "hi", "DD": "gu", "LD": "ml",
          "PY": "ta"}
LANGS = os.environ.get("LANGS", "en,hi,te,ta,kn,ml,mr,bn,gu,pa,od,as,ur").split(",")


def canonical(path_qs: str) -> str:
    u = urllib.parse.urlsplit(path_qs)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True) if k not in IGNORE and v != ""]
    parts = sorted(f"{k}={v}" for k, v in q)
    return u.path + ("?" + "&".join(parts) if parts else "")


def fname(key: str) -> str:
    return "k/" + hashlib.sha1(key.encode()).hexdigest()[:24] + ".json"


def jobs():
    j = ["/api/ads/active?limit=3", "/api/deeksha/rooms", "/api/live/youtube", "/api/youtube/channel",
         "/api/streams/active", "/api/live/streams", "/api/news/hero-mix?limit=40", "/api/news/breaking",
         "/api/news/international", "/api/news/national", "/api/news/categories", "/api/features",
         "/api/newsroom/team", "/api/widget/headlines", "/api/news/featured", "/api/teachings/today"]
    for L in LANGS:
        j += [f"/api/news/breaking?language={L}", f"/api/news/editors-picks?language={L}",
              f"/api/news/featured?language={L}", f"/api/news/international?limit=20&language={L}",
              f"/api/news/national?limit=20&language={L}", f"/api/news?category=india&language={L}&limit=40",
              f"/api/news?language={L}&limit=40", f"/api/teachings/today?language={L}",
              f"/api/news/playlist?kind=article&language={L}&category=india&limit=15&prepare=0"]
    # 2026-12-24 (owner: category pages showed state news in snapshot mode): each topic page's own list (English;
    # the Worker falls back to it for other languages and for ?location=)
    for C in ("politics", "business", "technology", "entertainment", "sports", "science", "health", "world"):
        j += [f"/api/news?category={C}&language=en&limit=40"]
    for S, nat in STATES.items():
        for L in dict.fromkeys([nat, "en"]):
            j += [f"/api/news?location={S}&language={L}&limit=40",
                  f"/api/news/playlist?kind=article&language={L}&location={S}&limit=20&prepare=0"]
        j += [f"/api/news/live-radio/{S}?limit=15",
              f"/api/news/playlist?kind=bulletin&language={nat}&location={S}&limit=15&prepare=0"]
    return j


# 2026-12-29 (owner: when another country is picked, the slides must show that country's own states/regions,
# in its own language, only fresh news). Google News regional search per region -> hero/<CC>.json
HERO_REGIONS = json.loads('{"US": {"lang": "en", "hl": "en-US", "ceid": "US:en", "regions": [["CA", "California"], ["TX", "Texas"], ["NY", "New York"], ["FL", "Florida"], ["IL", "Illinois"], ["PA", "Pennsylvania"], ["OH", "Ohio"], ["GA", "Georgia state"], ["WA", "Washington state"], ["MI", "Michigan"]]}, "GB": {"lang": "en", "hl": "en-GB", "ceid": "GB:en", "regions": [["ENG", "England"], ["SCT", "Scotland"], ["WLS", "Wales"], ["NIR", "Northern Ireland"], ["LDN", "London"], ["MAN", "Manchester"], ["BIR", "Birmingham"]]}, "CA": {"lang": "en", "hl": "en-CA", "ceid": "CA:en", "regions": [["ON", "Ontario"], ["QC", "Quebec"], ["BC", "British Columbia"], ["AB", "Alberta"], ["MB", "Manitoba"], ["SK", "Saskatchewan"], ["NS", "Nova Scotia"]]}, "AU": {"lang": "en", "hl": "en-AU", "ceid": "AU:en", "regions": [["NSW", "New South Wales"], ["VIC", "Victoria"], ["QLD", "Queensland"], ["WA", "Western Australia"], ["SA", "South Australia"], ["TAS", "Tasmania"], ["ACT", "Canberra"]]}, "DE": {"lang": "de", "hl": "de", "ceid": "DE:de", "regions": [["BY", "Bayern"], ["BE", "Berlin"], ["NW", "Nordrhein-Westfalen"], ["BW", "Baden-Württemberg"], ["HH", "Hamburg"], ["HE", "Hessen"], ["NI", "Niedersachsen"], ["SN", "Sachsen"]]}, "FR": {"lang": "fr", "hl": "fr", "ceid": "FR:fr", "regions": [["IDF", "Île-de-France"], ["ARA", "Auvergne-Rhône-Alpes"], ["PAC", "Provence-Alpes-Côte d\'Azur"], ["OCC", "Occitanie"], ["NAQ", "Nouvelle-Aquitaine"], ["HDF", "Hauts-de-France"], ["BRE", "Bretagne"], ["GES", "Grand Est"]]}, "JP": {"lang": "ja", "hl": "ja", "ceid": "JP:ja", "regions": [["13", "東京"], ["27", "大阪"], ["14", "神奈川"], ["23", "愛知"], ["01", "北海道"], ["40", "福岡"], ["26", "京都"]]}, "CN": {"lang": "zh", "hl": "zh-CN", "ceid": "CN:zh-Hans", "regions": [["BJ", "北京"], ["SH", "上海"], ["GD", "广东"], ["ZJ", "浙江"], ["JS", "江苏"], ["SC", "四川"], ["HB", "湖北"]]}, "RU": {"lang": "ru", "hl": "ru", "ceid": "RU:ru", "regions": [["MOW", "Москва"], ["SPE", "Санкт-Петербург"], ["KDA", "Краснодарский край"], ["SVE", "Свердловская область"], ["TA", "Татарстан"], ["NVS", "Новосибирск"]]}, "BR": {"lang": "pt", "hl": "pt-BR", "ceid": "BR:pt-419", "regions": [["SP", "São Paulo"], ["RJ", "Rio de Janeiro"], ["MG", "Minas Gerais"], ["BA", "Bahia"], ["RS", "Rio Grande do Sul"], ["PR", "Paraná"], ["PE", "Pernambuco"]]}, "ZA": {"lang": "en", "hl": "en-ZA", "ceid": "ZA:en", "regions": [["GP", "Gauteng"], ["WC", "Western Cape"], ["KZN", "KwaZulu-Natal"], ["EC", "Eastern Cape"], ["FS", "Free State"], ["LP", "Limpopo"]]}, "AE": {"lang": "ar", "hl": "ar", "ceid": "AE:ar", "regions": [["DU", "دبي"], ["AZ", "أبوظبي"], ["SH", "الشارقة"], ["AJ", "عجمان"], ["RK", "رأس الخيمة"], ["FU", "الفجيرة"]]}, "SA": {"lang": "ar", "hl": "ar", "ceid": "SA:ar", "regions": [["RI", "الرياض"], ["MK", "مكة"], ["MD", "المدينة المنورة"], ["EP", "المنطقة الشرقية"], ["AS", "عسير"], ["QS", "القصيم"]]}, "SG": {"lang": "en", "hl": "en-SG", "ceid": "SG:en", "regions": [["CEN", "Central Singapore"], ["EST", "East Singapore"], ["NOR", "North Singapore"], ["WST", "West Singapore"], ["JUR", "Jurong"], ["WDL", "Woodlands Singapore"]]}, "MY": {"lang": "ms", "hl": "ms-MY", "ceid": "MY:ms", "regions": [["SGR", "Selangor"], ["KUL", "Kuala Lumpur"], ["JHR", "Johor"], ["PNG", "Pulau Pinang"], ["SBH", "Sabah"], ["SWK", "Sarawak"], ["PRK", "Perak"]]}, "NZ": {"lang": "en", "hl": "en-NZ", "ceid": "NZ:en", "regions": [["AUK", "Auckland"], ["WGN", "Wellington"], ["CAN", "Canterbury"], ["WKO", "Waikato"], ["OTA", "Otago"], ["BOP", "Bay of Plenty"]]}, "KR": {"lang": "ko", "hl": "ko", "ceid": "KR:ko", "regions": [["11", "서울"], ["26", "부산"], ["41", "경기도"], ["28", "인천"], ["27", "대구"], ["30", "대전"], ["29", "광주"]]}, "IT": {"lang": "it", "hl": "it", "ceid": "IT:it", "regions": [["LOM", "Lombardia"], ["LAZ", "Lazio"], ["CAM", "Campania"], ["SIC", "Sicilia"], ["VEN", "Veneto"], ["PIE", "Piemonte"], ["TOS", "Toscana"], ["EMR", "Emilia-Romagna"]]}, "ES": {"lang": "es", "hl": "es", "ceid": "ES:es", "regions": [["MD", "Madrid"], ["CT", "Cataluña"], ["AN", "Andalucía"], ["VC", "Comunidad Valenciana"], ["GA", "Galicia"], ["PV", "País Vasco"], ["CL", "Castilla y León"]]}, "NL": {"lang": "nl", "hl": "nl", "ceid": "NL:nl", "regions": [["NH", "Noord-Holland"], ["ZH", "Zuid-Holland"], ["UT", "Utrecht"], ["NB", "Noord-Brabant"], ["GE", "Gelderland"], ["GR", "Groningen"], ["LI", "Limburg"]]}, "AR": {"lang": "es", "hl": "es-419", "ceid": "AR:es-419", "regions": [["BA", "Buenos Aires"], ["CBA", "Córdoba"], ["SF", "Santa Fe"], ["MZA", "Mendoza"], ["TUC", "Tucumán"], ["SAL", "Salta"], ["NQN", "Neuquén"], ["ROS", "Rosario"]]}, "AT": {"lang": "de", "hl": "de-AT", "ceid": "AT:de", "regions": [["W", "Wien"], ["NO", "Niederösterreich"], ["OO", "Oberösterreich"], ["ST", "Steiermark"], ["T", "Tirol"], ["S", "Salzburg"], ["K", "Kärnten"], ["V", "Vorarlberg"]]}, "BD": {"lang": "bn", "hl": "bn", "ceid": "BD:bn", "regions": [["DHA", "ঢাকা"], ["CTG", "চট্টগ্রাম"], ["RAJ", "রাজশাহী"], ["KHU", "খুলনা"], ["SYL", "সিলেট"], ["BAR", "বরিশাল"], ["RAN", "রংপুর"], ["MYM", "ময়মনসিংহ"]]}, "BE": {"lang": "fr", "hl": "fr", "ceid": "BE:fr", "regions": [["BRU", "Bruxelles"], ["WAL", "Wallonie"], ["VLG", "Flandre"], ["LGE", "Liège"], ["CHA", "Charleroi"], ["NAM", "Namur"], ["ANT", "Anvers"]]}, "BG": {"lang": "bg", "hl": "bg", "ceid": "BG:bg", "regions": [["SOF", "София"], ["PDV", "Пловдив"], ["VAR", "Варна"], ["BGS", "Бургас"], ["RSE", "Русе"], ["SZR", "Стара Загора"]]}, "BW": {"lang": "en", "hl": "en-BW", "ceid": "BW:en", "regions": [["GAB", "Gaborone"], ["FRA", "Francistown"], ["MAU", "Maun"], ["SER", "Serowe"], ["PAL", "Palapye"], ["LOB", "Lobatse"]]}, "CH": {"lang": "de", "hl": "de-CH", "ceid": "CH:de", "regions": [["ZH", "Zürich"], ["BE", "Bern"], ["BS", "Basel"], ["GE", "Genf"], ["LU", "Luzern"], ["SG", "St. Gallen"], ["TI", "Tessin"], ["VD", "Waadt"]]}, "CL": {"lang": "es", "hl": "es-419", "ceid": "CL:es-419", "regions": [["RM", "Santiago de Chile"], ["VS", "Valparaíso"], ["BI", "Biobío"], ["AN", "Antofagasta"], ["AR", "Araucanía"], ["CO", "Coquimbo"], ["LL", "Los Lagos"]]}, "CO": {"lang": "es", "hl": "es-419", "ceid": "CO:es-419", "regions": [["DC", "Bogotá"], ["ANT", "Antioquia"], ["VAC", "Valle del Cauca"], ["ATL", "Atlántico"], ["SAN", "Santander"], ["CTG", "Cartagena"], ["CUN", "Cundinamarca"]]}, "CU": {"lang": "es", "hl": "es-419", "ceid": "CU:es-419", "regions": [["HAB", "La Habana"], ["SCU", "Santiago de Cuba"], ["HOL", "Holguín"], ["CAM", "Camagüey"], ["MAT", "Matanzas"], ["VCL", "Villa Clara"]]}, "CZ": {"lang": "cs", "hl": "cs", "ceid": "CZ:cs", "regions": [["PHA", "Praha"], ["BRN", "Brno"], ["OST", "Ostrava"], ["PLZ", "Plzeň"], ["OLO", "Olomouc"], ["LIB", "Liberec"], ["CBU", "České Budějovice"]]}, "EG": {"lang": "ar", "hl": "ar", "ceid": "EG:ar", "regions": [["CAI", "القاهرة"], ["ALX", "الإسكندرية"], ["GZ", "الجيزة"], ["LX", "الأقصر"], ["ASN", "أسوان"], ["PTS", "بورسعيد"], ["DK", "الدقهلية"]]}, "ET": {"lang": "en", "hl": "en-ET", "ceid": "ET:en", "regions": [["AA", "Addis Ababa"], ["OR", "Oromia"], ["AM", "Amhara"], ["TI", "Tigray"], ["BD", "Bahir Dar"], ["HW", "Hawassa"], ["DD", "Dire Dawa"]]}, "GH": {"lang": "en", "hl": "en-GH", "ceid": "GH:en", "regions": [["ACC", "Accra"], ["KUM", "Kumasi"], ["TAM", "Tamale"], ["TAK", "Takoradi"], ["CC", "Cape Coast"], ["VOL", "Volta Region"]]}, "GR": {"lang": "el", "hl": "el", "ceid": "GR:el", "regions": [["ATH", "Αθήνα"], ["THE", "Θεσσαλονίκη"], ["CRE", "Κρήτη"], ["PAT", "Πάτρα"], ["PEL", "Πελοπόννησος"], ["EPI", "Ήπειρος"], ["THS", "Θεσσαλία"]]}, "HK": {"lang": "zh", "hl": "zh-HK", "ceid": "HK:zh-Hant", "regions": [["KLN", "九龍"], ["HKI", "香港島"], ["NT", "新界"], ["ST", "沙田"], ["YL", "元朗"], ["KT", "觀塘"], ["TM", "屯門"]]}, "HU": {"lang": "hu", "hl": "hu", "ceid": "HU:hu", "regions": [["BU", "Budapest"], ["DE", "Debrecen"], ["SZ", "Szeged"], ["PS", "Pécs"], ["GY", "Győr"], ["MI", "Miskolc"], ["PE", "Pest megye"]]}, "ID": {"lang": "id", "hl": "id", "ceid": "ID:id", "regions": [["JK", "Jakarta"], ["JB", "Jawa Barat"], ["JT", "Jawa Tengah"], ["JI", "Jawa Timur"], ["BA", "Bali"], ["SU", "Sumatera Utara"], ["SN", "Sulawesi Selatan"], ["BT", "Banten"]]}, "IE": {"lang": "en", "hl": "en-IE", "ceid": "IE:en", "regions": [["D", "Dublin"], ["C", "Cork"], ["G", "Galway"], ["L", "Limerick"], ["W", "Waterford"], ["KY", "Kerry"], ["DL", "Donegal"]]}, "IL": {"lang": "he", "hl": "he", "ceid": "IL:he", "regions": [["JM", "ירושלים"], ["TA", "תל אביב"], ["HA", "חיפה"], ["BS", "באר שבע"], ["AS", "אשדוד"], ["NT", "נתניה"], ["EI", "אילת"]]}, "KE": {"lang": "en", "hl": "en-KE", "ceid": "KE:en", "regions": [["NBO", "Nairobi"], ["MBA", "Mombasa"], ["KIS", "Kisumu"], ["NAK", "Nakuru"], ["ELD", "Eldoret"], ["KIA", "Kiambu"], ["MAC", "Machakos"]]}, "LB": {"lang": "ar", "hl": "ar", "ceid": "LB:ar", "regions": [["BEY", "بيروت"], ["TRI", "طرابلس"], ["SAI", "صيدا"], ["TYR", "صور"], ["BEQ", "البقاع"], ["JL", "جبل لبنان"], ["NAB", "النبطية"]]}, "LT": {"lang": "lt", "hl": "lt", "ceid": "LT:lt", "regions": [["VL", "Vilnius"], ["KU", "Kaunas"], ["KL", "Klaipėda"], ["SA", "Šiauliai"], ["PN", "Panevėžys"], ["AL", "Alytus"]]}, "LV": {"lang": "lv", "hl": "lv", "ceid": "LV:lv", "regions": [["RIX", "Rīga"], ["DGP", "Daugavpils"], ["LPX", "Liepāja"], ["JEL", "Jelgava"], ["JUR", "Jūrmala"], ["VEN", "Ventspils"]]}, "MA": {"lang": "fr", "hl": "fr", "ceid": "MA:fr", "regions": [["CAS", "Casablanca"], ["RBA", "Rabat"], ["RAK", "Marrakech"], ["FES", "Fès"], ["TNG", "Tanger"], ["AGA", "Agadir"], ["OUJ", "Oujda"]]}, "MX": {"lang": "es", "hl": "es-419", "ceid": "MX:es-419", "regions": [["CMX", "Ciudad de México"], ["JAL", "Jalisco"], ["NLE", "Nuevo León"], ["MEX", "Estado de México"], ["PUE", "Puebla"], ["VER", "Veracruz"], ["YUC", "Yucatán"], ["BC", "Baja California"]]}, "NA": {"lang": "en", "hl": "en-NA", "ceid": "NA:en", "regions": [["WDH", "Windhoek"], ["WVB", "Walvis Bay"], ["SWP", "Swakopmund"], ["OSH", "Oshakati"], ["RUN", "Rundu"], ["KAT", "Katima Mulilo"]]}, "NG": {"lang": "en", "hl": "en-NG", "ceid": "NG:en", "regions": [["LA", "Lagos"], ["FC", "Abuja"], ["KN", "Kano"], ["RI", "Rivers State"], ["OY", "Oyo State"], ["KD", "Kaduna"], ["EN", "Enugu"], ["AN", "Anambra"]]}, "NO": {"lang": "no", "hl": "no", "ceid": "NO:no", "regions": [["OSL", "Oslo"], ["BGO", "Bergen"], ["TRD", "Trondheim"], ["SVG", "Stavanger"], ["TOS", "Tromsø"], ["KRS", "Kristiansand"], ["AKH", "Akershus"]]}, "PE": {"lang": "es", "hl": "es-419", "ceid": "PE:es-419", "regions": [["LIM", "Lima"], ["ARE", "Arequipa"], ["CUS", "Cusco"], ["LAL", "La Libertad"], ["PIU", "Piura"], ["LAM", "Lambayeque"], ["JUN", "Junín"]]}, "PH": {"lang": "en", "hl": "en-PH", "ceid": "PH:en", "regions": [["NCR", "Metro Manila"], ["CEB", "Cebu"], ["DAV", "Davao"], ["QC", "Quezon City"], ["ILO", "Iloilo"], ["PAM", "Pampanga"], ["BAG", "Baguio"]]}, "PK": {"lang": "en", "hl": "en-PK", "ceid": "PK:en", "regions": [["PB", "Punjab"], ["SD", "Sindh"], ["KP", "Khyber Pakhtunkhwa"], ["BA", "Balochistan"], ["IS", "Islamabad"], ["KHI", "Karachi"], ["LHE", "Lahore"]]}, "PL": {"lang": "pl", "hl": "pl", "ceid": "PL:pl", "regions": [["WAW", "Warszawa"], ["KRK", "Kraków"], ["WRO", "Wrocław"], ["POZ", "Poznań"], ["GDN", "Gdańsk"], ["LOD", "Łódź"], ["KAT", "Katowice"], ["SZZ", "Szczecin"]]}, "PT": {"lang": "pt", "hl": "pt-PT", "ceid": "PT:pt-150", "regions": [["LIS", "Lisboa"], ["POR", "Porto"], ["BRG", "Braga"], ["COI", "Coimbra"], ["FAR", "Faro"], ["MAD", "Madeira"], ["ACO", "Açores"], ["SET", "Setúbal"]]}, "RO": {"lang": "ro", "hl": "ro", "ceid": "RO:ro", "regions": [["B", "București"], ["CJ", "Cluj"], ["IS", "Iași"], ["TM", "Timișoara"], ["CT", "Constanța"], ["BV", "Brașov"], ["DJ", "Craiova"]]}, "RS": {"lang": "sr", "hl": "sr", "ceid": "RS:sr", "regions": [["BEG", "Београд"], ["NS", "Нови Сад"], ["NI", "Ниш"], ["KG", "Крагујевац"], ["SU", "Суботица"], ["VO", "Војводина"]]}, "SE": {"lang": "sv", "hl": "sv", "ceid": "SE:sv", "regions": [["STO", "Stockholm"], ["GOT", "Göteborg"], ["MMA", "Malmö"], ["UPP", "Uppsala"], ["SKA", "Skåne"], ["NBO", "Norrbotten"], ["OGO", "Östergötland"]]}, "SI": {"lang": "sl", "hl": "sl", "ceid": "SI:sl", "regions": [["LJU", "Ljubljana"], ["MAR", "Maribor"], ["CEL", "Celje"], ["KRA", "Kranj"], ["KOP", "Koper"], ["NME", "Novo mesto"]]}, "SK": {"lang": "sk", "hl": "sk", "ceid": "SK:sk", "regions": [["BA", "Bratislava"], ["KE", "Košice"], ["PO", "Prešov"], ["ZA", "Žilina"], ["NR", "Nitra"], ["BB", "Banská Bystrica"], ["TT", "Trnava"]]}, "SN": {"lang": "fr", "hl": "fr", "ceid": "SN:fr", "regions": [["DK", "Dakar"], ["TH", "Thiès"], ["TB", "Touba"], ["ZG", "Ziguinchor"], ["KL", "Kaolack"], ["MB", "Mbour"]]}, "TH": {"lang": "th", "hl": "th", "ceid": "TH:th", "regions": [["BKK", "กรุงเทพ"], ["CNX", "เชียงใหม่"], ["HKT", "ภูเก็ต"], ["KKC", "ขอนแก่น"], ["CBI", "ชลบุรี"], ["NMA", "นครราชสีมา"], ["SKA", "สงขลา"]]}, "TR": {"lang": "tr", "hl": "tr", "ceid": "TR:tr", "regions": [["IST", "İstanbul"], ["ANK", "Ankara"], ["IZM", "İzmir"], ["BUR", "Bursa"], ["ANT", "Antalya"], ["ADA", "Adana"], ["KON", "Konya"], ["GAZ", "Gaziantep"]]}, "TW": {"lang": "zh", "hl": "zh-TW", "ceid": "TW:zh-Hant", "regions": [["TPE", "台北"], ["NWT", "新北"], ["TXG", "台中"], ["TNN", "台南"], ["KHH", "高雄"], ["TAO", "桃園"], ["HSZ", "新竹"]]}, "TZ": {"lang": "en", "hl": "en-TZ", "ceid": "TZ:en", "regions": [["DAR", "Dar es Salaam"], ["DOD", "Dodoma"], ["ARU", "Arusha"], ["MWZ", "Mwanza"], ["ZNZ", "Zanzibar"], ["MBY", "Mbeya"], ["TGA", "Tanga"]]}, "UA": {"lang": "uk", "hl": "uk", "ceid": "UA:uk", "regions": [["KYV", "Київ"], ["KHR", "Харків"], ["ODS", "Одеса"], ["LVV", "Львів"], ["DNP", "Дніпро"], ["ZPR", "Запоріжжя"], ["KHS", "Херсон"]]}, "UG": {"lang": "en", "hl": "en-UG", "ceid": "UG:en", "regions": [["KLA", "Kampala"], ["EBB", "Entebbe"], ["GUL", "Gulu"], ["JIN", "Jinja"], ["MBR", "Mbarara"], ["MBL", "Mbale"], ["WAK", "Wakiso"]]}, "VE": {"lang": "es", "hl": "es-419", "ceid": "VE:es-419", "regions": [["CCS", "Caracas"], ["ZUL", "Zulia"], ["CAR", "Carabobo"], ["LAR", "Lara"], ["ANZ", "Anzoátegui"], ["MER", "Mérida"], ["TAC", "Táchira"]]}, "VN": {"lang": "vi", "hl": "vi", "ceid": "VN:vi", "regions": [["HN", "Hà Nội"], ["SG", "TP Hồ Chí Minh"], ["DN", "Đà Nẵng"], ["HP", "Hải Phòng"], ["CT", "Cần Thơ"], ["KH", "Khánh Hòa"], ["QN", "Quảng Ninh"]]}, "ZW": {"lang": "en", "hl": "en-ZW", "ceid": "ZW:en", "regions": [["HRE", "Harare"], ["BYO", "Bulawayo"], ["MUT", "Mutare"], ["GWE", "Gweru"], ["MVZ", "Masvingo"], ["VFA", "Victoria Falls"]]}}')


async def hero_regions(c):
    import re, html as _h
    from email.utils import parsedate_to_datetime
    sem = asyncio.Semaphore(6)

    def clean(x):
        x = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", x or "", flags=re.S)
        return _h.unescape(re.sub(r"<[^>]+>", " ", _h.unescape(x))).strip()

    async def region(cc, ed, code, name):
        q = urllib.parse.quote(name + " when:6h")
        url = f"https://news.google.com/rss/search?q={q}&hl={urllib.parse.quote(ed['hl'])}&gl={cc}&ceid={urllib.parse.quote(ed['ceid'])}"
        async with sem:
            try:
                r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
                if r.status_code != 200:
                    return []
            except Exception:  # noqa: BLE001
                return []
        out = []
        for it in re.findall(r"<item>(.*?)</item>", r.text, flags=re.S)[:8]:
            g = lambda t: (re.search(rf"<{t}[^>]*>(.*?)</{t}>", it, flags=re.S) or [None, ""])[1]
            title, src = clean(g("title")), clean(g("source"))
            if src and title.endswith(" - " + src):
                title = title[: -len(src) - 3]
            try:
                pub = parsedate_to_datetime(g("pubDate")).astimezone(timezone.utc).isoformat()
            except Exception:  # noqa: BLE001
                continue
            link = clean(g("link"))
            out.append({"article_id": "hero_" + hashlib.sha1(link.encode()).hexdigest()[:10], "title": title, "text": title,
                        "summary": "", "link": link, "source": src or "Google News", "category": "state",
                        "published_at": pub, "country": cc, "state": code, "state_name": name, "hero_kind": "state",
                        "hero_feed": code, "hero_lang": ed["lang"]})
        return out

    os.makedirs(OUT + "/hero", exist_ok=True)
    # 2026-12-30: 69 countries -> fetch every country's regions at once (semaphore keeps Google at 8 parallel)
    all_lists = await asyncio.gather(*(asyncio.gather(*(region(cc, ed, code, name) for code, name in ed["regions"]))
                                       for cc, ed in HERO_REGIONS.items()))
    for (cc, ed), lists in zip(HERO_REGIONS.items(), all_lists):
        seen, arts = set(), []
        for l in lists:
            for a in l[:6]:
                k = a["title"].lower()[:70]
                if k and k not in seen:
                    seen.add(k); arts.append(a)
        arts.sort(key=lambda a: a["published_at"], reverse=True)
        with open(f"{OUT}/hero/{cc}.json", "w") as fh:
            json.dump({"country": cc, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "states": [{"code": a, "name": b} for a, b in ed["regions"]], "articles": arts}, fh,
                      ensure_ascii=False, separators=(",", ":"))


async def main():
    os.makedirs(OUT + "/k", exist_ok=True); os.makedirs(OUT + "/x", exist_ok=True)
    keys, stats, expand = {}, {"ok": 0, "fail": 0, "failed": []}, {}
    sem = asyncio.Semaphore(CONC)
    t0 = time.time()
    async with httpx.AsyncClient(timeout=90, follow_redirects=False, trust_env=False) as c:
        async def one(p):
            async with sem:
                for attempt in range(2):
                    try:
                        r = await c.get(BASE + p)
                        if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                            txt = r.text.replace(BASE, ORIGIN_MARK).replace("http://localhost:8001", ORIGIN_MARK)
                            d = json.loads(txt)
                            if isinstance(d, dict) and "items" in d and "playlist" in p:
                                for it in d["items"]:
                                    if it.get("body") and it.get("link"):
                                        lang = urllib.parse.parse_qs(urllib.parse.urlsplit(p).query).get("language", ["en"])[0]
                                        expand[(lang, it["link"])] = {"expanded_content": it["body"], "title": it.get("spoken_title") or it.get("title")}
                                    # no audio in the snapshot: the page reads the story with its own voice
                                    it.pop("audio_url", None); it["ready"] = False
                                d["ready"] = 0
                            qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(p).query))
                            if urllib.parse.urlsplit(p).path == "/api/news" and qs.get("category") and isinstance(d, dict):
                                # validation: a topic list keeps only stories of that topic (2026-12-24)
                                C = qs["category"].lower()
                                arts = d.get("articles") or []
                                d["articles"] = [a for a in arts if str(a.get("category", "")).lower() == C]
                                d["total"] = len(d["articles"]); d["category_applied"] = C
                                if len(d["articles"]) != len(arts):
                                    stats.setdefault("category_dropped", {})[C] = len(arts) - len(d["articles"])
                            k = canonical(p)
                            f = fname(k)
                            with open(OUT + "/" + f, "w") as fh:
                                json.dump(d, fh, ensure_ascii=False, separators=(",", ":"))
                            keys[k] = f; stats["ok"] += 1
                            return
                        last = r.status_code
                    except Exception as e:  # noqa: BLE001
                        last = type(e).__name__
                    await asyncio.sleep(2)
                stats["fail"] += 1; stats["failed"].append([p, last])

        js = jobs()
        await asyncio.gather(*(one(p) for p in js))
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True, trust_env=False) as hc:
                await hero_regions(hc)
        except Exception as e:  # noqa: BLE001
            print("hero regions failed:", type(e).__name__)
        # intro sounds (small, rarely change)
        for L in LANGS:
            for g in ("female", "male"):
                try:
                    r = await c.get(f"{BASE}/api/news/intro/{L}/{g}.mp3?v=2")
                    if r.status_code == 200 and len(r.content) > 1000:
                        os.makedirs(f"{OUT}/b/intro/{L}", exist_ok=True)
                        open(f"{OUT}/b/intro/{L}/{g}.mp3", "wb").write(r.content)
                except Exception:  # noqa: BLE001
                    pass
    for (lang, link), v in expand.items():
        f = "x/" + hashlib.sha1(f"{lang}|{link}".encode()).hexdigest()[:24] + ".json"
        with open(OUT + "/" + f, "w") as fh:
            json.dump(v, fh, ensure_ascii=False, separators=(",", ":"))
    card = os.environ.get("CARD")
    if card and os.path.exists(card):
        from PIL import Image
        im = Image.open(card).convert("RGB").resize((1280, 716))
        os.makedirs(OUT + "/b", exist_ok=True)
        im.save(OUT + "/b/card.jpg", "JPEG", quality=85)
    stats.update(jobs=len(js), seconds=round(time.time() - t0), expand=len(expand))
    idx = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "keys": keys, "stats": stats}
    json.dump(idx, open(OUT + "/index.json", "w"), ensure_ascii=False, indent=0)
    print(json.dumps({k: v for k, v in stats.items() if k != "failed"}), "failed:", stats["failed"][:20])
    if stats["ok"] < len(js) * 0.5:
        sys.exit(2)


if __name__ == "__main__":
    asyncio.run(main())
