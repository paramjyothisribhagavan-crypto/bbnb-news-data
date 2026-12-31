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
HERO_REGIONS = json.loads('{"US": {"lang": "en", "hl": "en-US", "ceid": "US:en", "regions": [["CA", "California"], ["TX", "Texas"], ["NY", "New York"], ["FL", "Florida"], ["IL", "Illinois"], ["PA", "Pennsylvania"], ["OH", "Ohio"], ["GA", "Georgia state"], ["WA", "Washington state"], ["MI", "Michigan"], ["TN", "Tennessee"], ["NE", "Nebraska"], ["KS", "Kansas"], ["AZ", "Arizona"], ["NH", "New Hampshire"], ["KY", "Kentucky"], ["NJ", "New Jersey"], ["LA", "Louisiana"], ["CO", "Colorado"], ["UT", "Utah"], ["NM", "New Mexico"], ["MA", "Massachusetts"], ["CT", "Connecticut"], ["VA", "Virginia"], ["NV", "Nevada"], ["MD", "Maryland"], ["DC", "District of Columbia"], ["ME", "Maine"], ["DE", "Delaware"], ["VT", "Vermont"], ["OK", "Oklahoma"], ["MN", "Minnesota"], ["WI", "Wisconsin"], ["OR", "Oregon"], ["MO", "Missouri"], ["WV", "West Virginia"], ["HI", "Hawaii"], ["WY", "Wyoming"], ["MS", "Mississippi"], ["AK", "Alaska"], ["IA", "Iowa"], ["RI", "Rhode Island"], ["MT", "Montana"], ["ID", "Idaho"], ["AL", "Alabama"], ["SC", "South Carolina"], ["NC", "North Carolina"], ["AR", "Arkansas"], ["SD", "South Dakota"], ["ND", "North Dakota"], ["IN", "Indiana"]]}, "GB": {"lang": "en", "hl": "en-GB", "ceid": "GB:en", "regions": [["ENG", "England"], ["SCT", "Scotland"], ["WLS", "Wales"], ["NIR", "Northern Ireland"], ["LDN", "London"], ["MAN", "Manchester"], ["BIR", "Birmingham"]]}, "CA": {"lang": "en", "hl": "en-CA", "ceid": "CA:en", "regions": [["ON", "Ontario"], ["QC", "Quebec"], ["BC", "British Columbia"], ["AB", "Alberta"], ["MB", "Manitoba"], ["SK", "Saskatchewan"], ["NS", "Nova Scotia"], ["NB", "New Brunswick"], ["NU", "Nunavut"], ["NL", "Newfoundland and Labrador"], ["YT", "Yukon"], ["PE", "Prince Edward Island"], ["NT", "Northwest Territories"]]}, "AU": {"lang": "en", "hl": "en-AU", "ceid": "AU:en", "regions": [["NSW", "New South Wales"], ["VIC", "Victoria"], ["QLD", "Queensland"], ["WA", "Western Australia"], ["SA", "South Australia"], ["TAS", "Tasmania"], ["ACT", "Canberra"], ["ACT", "Australian Capital Territory"], ["NT", "Northern Territory"]]}, "DE": {"lang": "de", "hl": "de", "ceid": "DE:de", "regions": [["BY", "Bayern"], ["BE", "Berlin"], ["NW", "Nordrhein-Westfalen"], ["BW", "Baden-Württemberg"], ["HH", "Hamburg"], ["HE", "Hessen"], ["NI", "Niedersachsen"], ["SN", "Sachsen"], ["TH", "Thüringen"], ["SL", "Saarland"], ["RP", "Rheinland-Pfalz"], ["BB", "Brandenburg"], ["ST", "Sachsen-Anhalt"], ["MV", "Mecklenburg-Vorpommern"], ["SH", "Schleswig-Holstein"], ["HB", "Bremen"]]}, "FR": {"lang": "fr", "hl": "fr", "ceid": "FR:fr", "regions": [["IDF", "Île-de-France"], ["ARA", "Auvergne-Rhône-Alpes"], ["PAC", "Provence-Alpes-Côte d\'Azur"], ["OCC", "Occitanie"], ["NAQ", "Nouvelle-Aquitaine"], ["HDF", "Hauts-de-France"], ["BRE", "Bretagne"], ["GES", "Grand Est"], ["971", "Guadeloupe"], ["972", "Martinique"], ["973", "Guyane"], ["974", "La Réunion"], ["976", "Mayotte"], ["BFC", "Bourgogne-Franche-Comté"], ["BL", "Saint-Barthélemy"], ["CP", "Clipperton"], ["CVL", "Centre-Val de Loire"], ["GES", "Grand-Est"], ["MF", "Saint-Martin"], ["NC", "Nouvelle-Calédonie"], ["NOR", "Normandie"], ["PAC", "Provence-Alpes-Côte-d’Azur"], ["PDL", "Pays-de-la-Loire"], ["PF", "Polynésie française"], ["PM", "Saint-Pierre-et-Miquelon"], ["TF", "Terres australes françaises"], ["WF", "Wallis-et-Futuna"], ["20R", "Corse"]]}, "JP": {"lang": "ja", "hl": "ja", "ceid": "JP:ja", "regions": [["13", "東京"], ["27", "大阪"], ["14", "神奈川"], ["23", "愛知"], ["01", "北海道"], ["40", "福岡"], ["26", "京都"], ["14", "Kanagawa"], ["43", "Kumamoto"], ["29", "Nara"], ["01", "Hokkaido"], ["15", "Niigata"], ["44", "Oita"], ["30", "Wakayama"], ["16", "Toyama"], ["02", "Aomori"], ["45", "Miyazaki"], ["31", "Tottori"], ["17", "Ishikawa"], ["03", "Iwate"], ["46", "Kagoshima"], ["32", "Shimane"], ["18", "Fukui"], ["04", "Miyagi"], ["47", "Okinawa"], ["33", "Okayama"], ["19", "Yamanashi"], ["05", "Akita"], ["34", "Hiroshima"], ["20", "Nagano"], ["06", "Yamagata"], ["35", "Yamaguchi"], ["21", "Gifu"], ["07", "Fukushima"], ["36", "Tokushima"], ["22", "Shizuoka"], ["08", "Ibaraki"], ["37", "Kagawa"], ["23", "Aichi"], ["09", "Tochigi"], ["38", "Ehime"], ["24", "Mie"], ["10", "Gunma"], ["39", "Kochi"], ["25", "Shiga"], ["11", "Saitama"], ["40", "Fukuoka"], ["26", "Kyoto"], ["12", "Chiba"], ["41", "Saga"], ["27", "Osaka"], ["13", "Tokyo"], ["42", "Nagasaki"], ["28", "Hyogo"]]}, "CN": {"lang": "zh", "hl": "zh-CN", "ceid": "CN:zh-Hans", "regions": [["BJ", "北京"], ["SH", "上海"], ["GD", "广东"], ["ZJ", "浙江"], ["JS", "江苏"], ["SC", "四川"], ["HB", "湖北"], ["TW", "Taiwan Sheng"], ["JL", "Jilin Sheng"], ["BJ", "Beijing Shi"], ["XJ", "Xinjiang Uygur Zizhiqu"], ["JS", "Jiangsu Sheng"], ["CQ", "Chongqing Shi"], ["XZ", "Xizang Zizhiqu"], ["JX", "Jiangxi Sheng"], ["FJ", "Fujian Sheng"], ["YN", "Yunnan Sheng"], ["LN", "Liaoning Sheng"], ["GD", "Guangdong Sheng"], ["ZJ", "Zhejiang Sheng"], ["MO", "Macao SAR"], ["GS", "Gansu Sheng"], ["NM", "Nei Mongol Zizhiqu"], ["GX", "Guangxi Zhuangzu Zizhiqu"], ["NX", "Ningxia Huizu Zizhiqu"], ["GZ", "Guizhou Sheng"], ["QH", "Qinghai Sheng"], ["HA", "Henan Sheng"], ["SC", "Sichuan Sheng"], ["HB", "Hubei Sheng"], ["SD", "Shandong Sheng"], ["HE", "Hebei Sheng"], ["SH", "Shanghai Shi"], ["HI", "Hainan Sheng"], ["SN", "Shaanxi Sheng"], ["HK", "Hong Kong SAR"], ["SX", "Shanxi Sheng"], ["HL", "Heilongjiang Sheng"], ["TJ", "Tianjin Shi"], ["AH", "Anhui Sheng"], ["HN", "Hunan Sheng"]]}, "RU": {"lang": "ru", "hl": "ru", "ceid": "RU:ru", "regions": [["MOW", "Москва"], ["SPE", "Санкт-Петербург"], ["KDA", "Краснодарский край"], ["SVE", "Свердловская область"], ["TA", "Татарстан"], ["NVS", "Новосибирск"], ["KHA", "Khabarovskiy kray"], ["ZAB", "Zabaykal\'skiy kray"], ["KHM", "Khanty-Mansiyskiy avtonomnyy okrug"], ["KIR", "Kirovskaya oblast\'"], ["KK", "Khakasiya"], ["KL", "Kalmykiya"], ["KLU", "Kaluzhskaya oblast\'"], ["KO", "Komi"], ["KOS", "Kostromskaya oblast\'"], ["KR", "Kareliya"], ["KRS", "Kurskaya oblast\'"], ["KYA", "Krasnoyarskiy kray"], ["LEN", "Leningradskaya oblast\'"], ["LIP", "Lipetskaya oblast\'"], ["MAG", "Magadanskaya oblast\'"], ["ME", "Mariy El"], ["MO", "Mordoviya"], ["MOS", "Moskovskaya oblast\'"], ["MOW", "Moskva"], ["MUR", "Murmanskaya oblast\'"], ["NEN", "Nenetskiy avtonomnyy okrug"], ["NGR", "Novgorodskaya oblast\'"], ["NIZ", "Nizhegorodskaya oblast\'"], ["NVS", "Novosibirskaya oblast\'"], ["OMS", "Omskaya oblast\'"], ["ORE", "Orenburgskaya oblast\'"], ["ORL", "Orlovskaya oblast\'"], ["PER", "Permskiy kray"], ["PNZ", "Penzenskaya oblast\'"], ["PRI", "Primorskiy kray"], ["PSK", "Pskovskaya oblast\'"], ["ROS", "Rostovskaya oblast\'"], ["RYA", "Ryazanskaya oblast\'"], ["AD", "Adygeya"], ["SA", "Saha"], ["AL", "Altay"], ["SAK", "Sakhalinskaya oblast\'"], ["ALT", "Altayskiy kray"], ["SAM", "Samarskaya oblast\'"], ["AMU", "Amurskaya oblast\'"], ["SAR", "Saratovskaya oblast\'"], ["ARK", "Arkhangel\'skaya oblast\'"], ["SE", "Severnaya Osetiya"], ["AST", "Astrakhanskaya oblast\'"], ["SMO", "Smolenskaya oblast\'"], ["BA", "Bashkortostan"], ["SPE", "Sankt-Peterburg"], ["BEL", "Belgorodskaya oblast\'"], ["STA", "Stavropol\'skiy kray"], ["BRY", "Bryanskaya oblast\'"], ["SVE", "Sverdlovskaya oblast\'"], ["BU", "Buryatiya"], ["TA", "Tatarstan"], ["CE", "Chechenskaya Respublika"], ["TAM", "Tambovskaya oblast\'"], ["CHE", "Chelyabinskaya oblast\'"], ["TOM", "Tomskaya oblast\'"], ["CHU", "Chukotskiy avtonomnyy okrug"], ["TUL", "Tul\'skaya oblast\'"], ["CU", "Chuvashskaya Respublika"], ["TVE", "Tverskaya oblast\'"], ["DA", "Dagestan"], ["TY", "Tyva"], ["IN", "Ingushetiya"], ["TYU", "Tyumenskaya oblast\'"], ["IRK", "Irkutskaya oblast\'"], ["UD", "Udmurtskaya Respublika"], ["IVA", "Ivanovskaya oblast\'"], ["ULY", "Ul\'yanovskaya oblast\'"], ["KAM", "Kamchatskiy kray"], ["VGG", "Volgogradskaya oblast\'"], ["KB", "Kabardino-Balkarskaya Respublika"], ["VLA", "Vladimirskaya oblast\'"], ["KC", "Karachayevo-Cherkesskaya Respublika"], ["VLG", "Vologodskaya oblast\'"], ["KDA", "Krasnodarskiy kray"], ["VOR", "Voronezhskaya oblast\'"], ["KEM", "Kemerovskaya oblast\'"], ["YAN", "Yamalo-Nenetskiy avtonomnyy okrug"], ["KGD", "Kaliningradskaya oblast\'"], ["YAR", "Yaroslavskaya oblast\'"], ["KGN", "Kurganskaya oblast\'"], ["YEV", "Yevreyskaya avtonomnaya oblast\'"]]}, "BR": {"lang": "pt", "hl": "pt-BR", "ceid": "BR:pt-419", "regions": [["SP", "São Paulo"], ["RJ", "Rio de Janeiro"], ["MG", "Minas Gerais"], ["BA", "Bahia"], ["RS", "Rio Grande do Sul"], ["PR", "Paraná"], ["PE", "Pernambuco"], ["RR", "Roraima"], ["ES", "Espírito Santo"], ["GO", "Goiás"], ["SC", "Santa Catarina"], ["MA", "Maranhão"], ["SE", "Sergipe"], ["MS", "Mato Grosso do Sul"], ["TO", "Tocantins"], ["MT", "Mato Grosso"], ["PA", "Pará"], ["AC", "Acre"], ["PB", "Paraíba"], ["AL", "Alagoas"], ["PI", "Piauí"], ["AM", "Amazonas"], ["AP", "Amapá"], ["RN", "Rio Grande do Norte"], ["CE", "Ceará"], ["RO", "Rondônia"], ["DF", "Distrito Federal"]]}, "ZA": {"lang": "en", "hl": "en-ZA", "ceid": "ZA:en", "regions": [["GP", "Gauteng"], ["WC", "Western Cape"], ["KZN", "KwaZulu-Natal"], ["EC", "Eastern Cape"], ["FS", "Free State"], ["LP", "Limpopo"], ["MP", "Mpumalanga"], ["NC", "Northern Cape"], ["NW", "North-West"]]}, "AE": {"lang": "ar", "hl": "ar", "ceid": "AE:ar", "regions": [["DU", "دبي"], ["AZ", "أبوظبي"], ["SH", "الشارقة"], ["AJ", "عجمان"], ["RK", "رأس الخيمة"], ["FU", "الفجيرة"], ["SH", "Ash Shāriqah"], ["DU", "Dubayy"], ["UQ", "Umm al Qaywayn"], ["FU", "Al Fujayrah"], ["AJ", "‘Ajmān"], ["RK", "Ra’s al Khaymah"], ["AZ", "Abū Z̧aby"]]}, "SA": {"lang": "ar", "hl": "ar", "ceid": "SA:ar", "regions": [["RI", "الرياض"], ["MK", "مكة"], ["MD", "المدينة المنورة"], ["EP", "المنطقة الشرقية"], ["AS", "عسير"], ["QS", "القصيم"], ["08", "Al Ḩudūd ash Shamālīyah"], ["12", "Al Jawf"], ["05", "Al Qaşīm"], ["09", "Jāzān"], ["02", "Makkah al Mukarramah"], ["14", "\'Asīr"], ["06", "Ḩā\'il"], ["10", "Najrān"], ["03", "Al Madīnah al Munawwarah"], ["07", "Tabūk"], ["11", "Al Bāḩah"], ["04", "Ash Sharqīyah"], ["01", "Ar Riyāḑ"]]}, "SG": {"lang": "en", "hl": "en-SG", "ceid": "SG:en", "regions": [["CEN", "Central Singapore"], ["EST", "East Singapore"], ["NOR", "North Singapore"], ["WST", "West Singapore"], ["JUR", "Jurong"], ["WDL", "Woodlands Singapore"]]}, "MY": {"lang": "ms", "hl": "ms-MY", "ceid": "MY:ms", "regions": [["SGR", "Selangor"], ["KUL", "Kuala Lumpur"], ["JHR", "Johor"], ["PNG", "Pulau Pinang"], ["SBH", "Sabah"], ["SWK", "Sarawak"], ["PRK", "Perak"], ["05", "Negeri Sembilan"], ["16", "Wilayah Persekutuan Putrajaya"], ["09", "Perlis"], ["02", "Kedah"], ["06", "Pahang"], ["03", "Kelantan"], ["14", "Wilayah Persekutuan Kuala Lumpur"], ["11", "Terengganu"], ["04", "Melaka"], ["15", "Wilayah Persekutuan Labuan"]]}, "NZ": {"lang": "en", "hl": "en-NZ", "ceid": "NZ:en", "regions": [["AUK", "Auckland"], ["WGN", "Wellington"], ["CAN", "Canterbury"], ["WKO", "Waikato"], ["OTA", "Otago"], ["BOP", "Bay of Plenty"], ["NSN", "Nelson"], ["TAS", "Tasman"], ["HKB", "Hawke\'s Bay"], ["WTC", "West Coast"], ["NTL", "Northland"], ["TKI", "Taranaki"], ["MBH", "Marlborough"], ["CIT", "Chatham Islands Territory"], ["WGN", "Greater Wellington"], ["MWT", "Manawatū-Whanganui"], ["STL", "Southland"], ["GIS", "Gisborne"]]}, "KR": {"lang": "ko", "hl": "ko", "ceid": "KR:ko", "regions": [["11", "서울"], ["26", "부산"], ["41", "경기도"], ["28", "인천"], ["27", "대구"], ["30", "대전"], ["29", "광주"], ["48", "Gyeongsangnam-do"], ["41", "Gyeonggi-do"], ["45", "Jeollabuk-do"], ["29", "Gwangju-gwangyeoksi"], ["49", "Jeju-teukbyeoljachido"], ["42", "Gangwon-teukbyeoljachido"], ["26", "Busan-gwangyeoksi"], ["46", "Jeollanam-do"], ["30", "Daejeon-gwangyeoksi"], ["50", "Sejong"], ["43", "Chungcheongbuk-do"], ["27", "Daegu-gwangyeoksi"], ["47", "Gyeongsangbuk-do"], ["31", "Ulsan-gwangyeoksi"], ["44", "Chungcheongnam-do"], ["28", "Incheon-gwangyeoksi"], ["11", "Seoul-teukbyeolsi"]]}, "IT": {"lang": "it", "hl": "it", "ceid": "IT:it", "regions": [["LOM", "Lombardia"], ["LAZ", "Lazio"], ["CAM", "Campania"], ["SIC", "Sicilia"], ["VEN", "Veneto"], ["PIE", "Piemonte"], ["TOS", "Toscana"], ["EMR", "Emilia-Romagna"], ["23", "Valle d\'Aosta"], ["32", "Trentino-Alto Adige"], ["36", "Friuli Venezia Giulia"], ["42", "Liguria"], ["55", "Umbria"], ["57", "Marche"], ["65", "Abruzzo"], ["67", "Molise"], ["75", "Puglia"], ["77", "Basilicata"], ["78", "Calabria"], ["88", "Sardegna"]]}, "ES": {"lang": "es", "hl": "es", "ceid": "ES:es", "regions": [["MD", "Madrid"], ["CT", "Cataluña"], ["AN", "Andalucía"], ["VC", "Comunidad Valenciana"], ["GA", "Galicia"], ["PV", "País Vasco"], ["CL", "Castilla y León"], ["CT", "Catalunya"], ["VC", "Valenciana"], ["RI", "La Rioja"], ["EX", "Extremadura"], ["MC", "Murcia"], ["CB", "Cantabria"], ["ML", "Melilla"], ["CE", "Ceuta"], ["NC", "Navarra"], ["CM", "Castilla-La Mancha"], ["IB", "Illes Balears"], ["CN", "Canarias"], ["AR", "Aragón"], ["AS", "Asturias"]]}, "NL": {"lang": "nl", "hl": "nl", "ceid": "NL:nl", "regions": [["NH", "Noord-Holland"], ["ZH", "Zuid-Holland"], ["UT", "Utrecht"], ["NB", "Noord-Brabant"], ["GE", "Gelderland"], ["GR", "Groningen"], ["LI", "Limburg"], ["DR", "Drenthe"], ["ZE", "Zeeland"], ["BQ2", "Saba"], ["OV", "Overijssel"], ["FL", "Flevoland"], ["BQ3", "Sint Eustatius"], ["AW", "Aruba"], ["SX", "Sint Maarten"], ["FR", "Fryslân"], ["CW", "Curaçao"], ["BQ1", "Bonaire"]]}, "AR": {"lang": "es", "hl": "es-419", "ceid": "AR:es-419", "regions": [["BA", "Buenos Aires"], ["CBA", "Córdoba"], ["SF", "Santa Fe"], ["MZA", "Mendoza"], ["TUC", "Tucumán"], ["SAL", "Salta"], ["NQN", "Neuquén"], ["ROS", "Rosario"], ["N", "Misiones"], ["P", "Formosa"], ["R", "Río Negro"], ["C", "Ciudad Autónoma de Buenos Aires"], ["D", "San Luis"], ["U", "Chubut"], ["E", "Entre Ríos"], ["V", "Tierra del Fuego"], ["F", "La Rioja"], ["W", "Corrientes"], ["G", "Santiago del Estero"], ["H", "Chaco"], ["Y", "Jujuy"], ["J", "San Juan"], ["Z", "Santa Cruz"], ["K", "Catamarca"], ["L", "La Pampa"]]}, "AT": {"lang": "de", "hl": "de-AT", "ceid": "AT:de", "regions": [["W", "Wien"], ["NO", "Niederösterreich"], ["OO", "Oberösterreich"], ["ST", "Steiermark"], ["T", "Tirol"], ["S", "Salzburg"], ["K", "Kärnten"], ["V", "Vorarlberg"], ["1", "Burgenland"]]}, "BD": {"lang": "bn", "hl": "bn", "ceid": "BD:bn", "regions": [["DHA", "ঢাকা"], ["CTG", "চট্টগ্রাম"], ["RAJ", "রাজশাহী"], ["KHU", "খুলনা"], ["SYL", "সিলেট"], ["BAR", "বরিশাল"], ["RAN", "রংপুর"], ["MYM", "ময়মনসিংহ"], ["A", "Barishal"], ["B", "Chattogram"], ["C", "Dhaka"], ["D", "Khulna"], ["E", "Rajshahi"], ["F", "Rangpur"], ["G", "Sylhet"], ["H", "Mymensingh"]]}, "BE": {"lang": "fr", "hl": "fr", "ceid": "BE:fr", "regions": [["BRU", "Bruxelles"], ["WAL", "Wallonie"], ["VLG", "Flandre"], ["LGE", "Liège"], ["CHA", "Charleroi"], ["NAM", "Namur"], ["ANT", "Anvers"]]}, "BG": {"lang": "bg", "hl": "bg", "ceid": "BG:bg", "regions": [["SOF", "София"], ["PDV", "Пловдив"], ["VAR", "Варна"], ["BGS", "Бургас"], ["RSE", "Русе"], ["SZR", "Стара Загора"], ["17", "Razgrad"], ["03", "Varna"], ["18", "Ruse"], ["04", "Veliko Tarnovo"], ["19", "Silistra"], ["05", "Vidin"], ["20", "Sliven"], ["06", "Vratsa"], ["21", "Smolyan"], ["07", "Gabrovo"], ["22", "Sofia"], ["08", "Dobrich"], ["09", "Kardzhali"], ["24", "Stara Zagora"], ["10", "Kyustendil"], ["25", "Targovishte"], ["11", "Lovech"], ["26", "Haskovo"], ["12", "Montana"], ["27", "Shumen"], ["13", "Pazardzhik"], ["28", "Yambol"], ["14", "Pernik"], ["01", "Blagoevgrad"], ["15", "Pleven"], ["16", "Plovdiv"], ["02", "Burgas"]]}, "BW": {"lang": "en", "hl": "en-BW", "ceid": "BW:en", "regions": [["GAB", "Gaborone"], ["FRA", "Francistown"], ["MAU", "Maun"], ["SER", "Serowe"], ["PAL", "Palapye"], ["LOB", "Lobatse"], ["ST", "Sowa Town"], ["KW", "Kweneng"], ["CH", "Chobe"], ["SE", "South East"], ["JW", "Jwaneng"], ["SO", "Southern"], ["KG", "Kgalagadi"], ["NE", "North East"], ["CE", "Central"], ["SP", "Selibe Phikwe"], ["KL", "Kgatleng"], ["NW", "North West"], ["GH", "Ghanzi"]]}, "CH": {"lang": "de", "hl": "de-CH", "ceid": "CH:de", "regions": [["ZH", "Zürich"], ["BE", "Bern"], ["BS", "Basel"], ["GE", "Genf"], ["LU", "Luzern"], ["SG", "St. Gallen"], ["TI", "Tessin"], ["VD", "Waadt"], ["NE", "Neuchâtel"], ["NW", "Nidwalden"], ["AG", "Aargau"], ["OW", "Obwalden"], ["SG", "Sankt Gallen"], ["AI", "Appenzell Innerrhoden"], ["SH", "Schaffhausen"], ["AR", "Appenzell Ausserrhoden"], ["SO", "Solothurn"], ["BE", "Berne"], ["SZ", "Schwyz"], ["BL", "Basel-Landschaft"], ["TG", "Thurgau"], ["BS", "Basel-Stadt"], ["TI", "Ticino"], ["FR", "Fribourg"], ["UR", "Uri"], ["GE", "Genève"], ["VD", "Vaud"], ["GL", "Glarus"], ["VS", "Valais"], ["GR", "Graubünden"], ["ZG", "Zug"], ["JU", "Jura"]]}, "CL": {"lang": "es", "hl": "es-419", "ceid": "CL:es-419", "regions": [["RM", "Santiago de Chile"], ["VS", "Valparaíso"], ["BI", "Biobío"], ["AN", "Antofagasta"], ["AR", "Araucanía"], ["CO", "Coquimbo"], ["LL", "Los Lagos"], ["RM", "Región Metropolitana de Santiago"], ["MA", "Magallanes"], ["AR", "La Araucanía"], ["AI", "Aisén del General Carlos Ibañez del Campo"], ["TA", "Tarapacá"], ["LI", "Libertador General Bernardo O\'Higgins"], ["ML", "Maule"], ["AT", "Atacama"], ["NB", "Ñuble"], ["LR", "Los Ríos"], ["AP", "Arica y Parinacota"]]}, "CO": {"lang": "es", "hl": "es-419", "ceid": "CO:es-419", "regions": [["DC", "Bogotá"], ["ANT", "Antioquia"], ["VAC", "Valle del Cauca"], ["ATL", "Atlántico"], ["SAN", "Santander"], ["CTG", "Cartagena"], ["CUN", "Cundinamarca"], ["PUT", "Putumayo"], ["CAU", "Cauca"], ["QUI", "Quindío"], ["CES", "Cesar"], ["RIS", "Risaralda"], ["CHO", "Chocó"], ["COR", "Córdoba"], ["SAP", "San Andrés"], ["AMA", "Amazonas"], ["SUC", "Sucre"], ["DC", "Distrito Capital de Bogotá"], ["TOL", "Tolima"], ["GUA", "Guainía"], ["ARA", "Arauca"], ["GUV", "Guaviare"], ["VAU", "Vaupés"], ["HUI", "Huila"], ["BOL", "Bolívar"], ["VID", "Vichada"], ["LAG", "La Guajira"], ["BOY", "Boyacá"], ["MAG", "Magdalena"], ["CAL", "Caldas"], ["MET", "Meta"], ["CAQ", "Caquetá"], ["NAR", "Nariño"], ["CAS", "Casanare"], ["NSA", "Norte de Santander"]]}, "CU": {"lang": "es", "hl": "es-419", "ceid": "CU:es-419", "regions": [["HAB", "La Habana"], ["SCU", "Santiago de Cuba"], ["HOL", "Holguín"], ["CAM", "Camagüey"], ["MAT", "Matanzas"], ["VCL", "Villa Clara"], ["16", "Mayabeque"], ["06", "Cienfuegos"], ["99", "Isla de la Juventud"], ["10", "Las Tunas"], ["14", "Guantánamo"], ["07", "Sancti Spíritus"], ["15", "Artemisa"], ["08", "Ciego de Ávila"], ["12", "Granma"], ["01", "Pinar del Río"]]}, "CZ": {"lang": "cs", "hl": "cs", "ceid": "CZ:cs", "regions": [["PHA", "Praha"], ["BRN", "Brno"], ["OST", "Ostrava"], ["PLZ", "Plzeň"], ["OLO", "Olomouc"], ["LIB", "Liberec"], ["CBU", "České Budějovice"], ["51", "Liberecký kraj"], ["52", "Královéhradecký kraj"], ["53", "Pardubický kraj"], ["20", "Středočeský kraj"], ["63", "Kraj Vysočina"], ["64", "Jihomoravský kraj"], ["31", "Jihočeský kraj"], ["71", "Olomoucký kraj"], ["72", "Zlínský kraj"], ["32", "Plzeňský kraj"], ["80", "Moravskoslezský kraj"], ["41", "Karlovarský kraj"], ["42", "Ústecký kraj"]]}, "EG": {"lang": "ar", "hl": "ar", "ceid": "EG:ar", "regions": [["CAI", "القاهرة"], ["ALX", "الإسكندرية"], ["GZ", "الجيزة"], ["LX", "الأقصر"], ["ASN", "أسوان"], ["PTS", "بورسعيد"], ["DK", "الدقهلية"], ["JS", "Janūb Sīnā\'"], ["ALX", "Al Iskandarīyah"], ["KB", "Al Qalyūbīyah"], ["KFS", "Kafr ash Shaykh"], ["ASN", "Aswān"], ["KN", "Qinā"], ["AST", "Asyūţ"], ["LX", "Al Uqşur"], ["BA", "Al Baḩr al Aḩmar"], ["MN", "Al Minyā"], ["BH", "Al Buḩayrah"], ["MNF", "Al Minūfīyah"], ["BNS", "Banī Suwayf"], ["MT", "Maţrūḩ"], ["C", "Al Qāhirah"], ["DK", "Ad Daqahlīyah"], ["PTS", "Būr Sa‘īd"], ["SHG", "Sūhāj"], ["DT", "Dumyāţ"], ["SHR", "Ash Sharqīyah"], ["FYM", "Al Fayyūm"], ["SIN", "Shamāl Sīnā\'"], ["GH", "Al Gharbīyah"], ["SUZ", "As Suways"], ["GZ", "Al Jīzah"], ["WAD", "Al Wādī al Jadīd"], ["IS", "Al Ismā\'īlīyah"]]}, "ET": {"lang": "en", "hl": "en-ET", "ceid": "ET:en", "regions": [["AA", "Addis Ababa"], ["OR", "Oromia"], ["AM", "Amhara"], ["TI", "Tigray"], ["BD", "Bahir Dar"], ["HW", "Hawassa"], ["DD", "Dire Dawa"], ["TI", "Tigrai"], ["GA", "Gambela Peoples"], ["SN", "Southern Nations"], ["AM", "Amara"], ["HA", "Harari People"], ["SO", "Somali"], ["BE", "Benshangul-Gumaz"], ["SW", "Southwest Ethiopia Peoples"], ["SI", "Sidama"], ["AF", "Afar"]]}, "GH": {"lang": "en", "hl": "en-GH", "ceid": "GH:en", "regions": [["ACC", "Accra"], ["KUM", "Kumasi"], ["TAM", "Tamale"], ["TAK", "Takoradi"], ["CC", "Cape Coast"], ["VOL", "Volta Region"], ["UW", "Upper West"], ["EP", "Eastern"], ["SV", "Savannah"], ["BE", "Bono East"], ["AA", "Greater Accra"], ["WN", "Western North"], ["NE", "North East"], ["TV", "Volta"], ["BO", "Bono"], ["WP", "Western"], ["NP", "Northern"], ["AF", "Ahafo"], ["UE", "Upper East"], ["CP", "Central"], ["OT", "Oti"], ["AH", "Ashanti"]]}, "GR": {"lang": "el", "hl": "el", "ceid": "GR:el", "regions": [["ATH", "Αθήνα"], ["THE", "Θεσσαλονίκη"], ["CRE", "Κρήτη"], ["PAT", "Πάτρα"], ["PEL", "Πελοπόννησος"], ["EPI", "Ήπειρος"], ["THS", "Θεσσαλία"], ["H", "Stereá Elláda"], ["A", "Anatolikí Makedonía kai Thráki"], ["E", "Thessalía"], ["L", "Nótio Aigaío"], ["I", "Attikí"], ["B", "Kentrikí Makedonía"], ["M", "Kríti"], ["F", "Ionía Nísia"], ["J", "Pelopónnisos"], ["C", "Dytikí Makedonía"], ["G", "Dytikí Elláda"], ["69", "Ágion Óros"], ["K", "Vóreio Aigaío"], ["D", "Ípeiros"]]}, "HK": {"lang": "zh", "hl": "zh-HK", "ceid": "HK:zh-Hant", "regions": [["KLN", "九龍"], ["HKI", "香港島"], ["NT", "新界"], ["ST", "沙田"], ["YL", "元朗"], ["KT", "觀塘"], ["TM", "屯門"]]}, "HU": {"lang": "hu", "hl": "hu", "ceid": "HU:hu", "regions": [["BU", "Budapest"], ["DE", "Debrecen"], ["SZ", "Szeged"], ["PS", "Pécs"], ["GY", "Győr"], ["MI", "Miskolc"], ["PE", "Pest megye"], ["VM", "Veszprém"], ["GS", "Győr-Moson-Sopron"], ["ZA", "Zala"], ["ZE", "Zalaegerszeg"], ["SF", "Székesfehérvár"], ["BA", "Baranya"], ["HB", "Hajdú-Bihar"], ["SH", "Szombathely"], ["HE", "Heves"], ["BC", "Békéscsaba"], ["SK", "Szolnok"], ["HV", "Hódmezővásárhely"], ["BE", "Békés"], ["SN", "Sopron"], ["JN", "Jász-Nagykun-Szolnok"], ["BK", "Bács-Kiskun"], ["SO", "Somogy"], ["KE", "Komárom-Esztergom"], ["SS", "Szekszárd"], ["KM", "Kecskemét"], ["BZ", "Borsod-Abaúj-Zemplén"], ["ST", "Salgótarján"], ["KV", "Kaposvár"], ["CS", "Csongrád-Csanád"], ["SZ", "Szabolcs-Szatmár-Bereg"], ["TB", "Tatabánya"], ["NK", "Nagykanizsa"], ["DU", "Dunaújváros"], ["TO", "Tolna"], ["NO", "Nógrád"], ["EG", "Eger"], ["VA", "Vas"], ["NY", "Nyíregyháza"], ["ER", "Érd"], ["PE", "Pest"], ["FE", "Fejér"]]}, "ID": {"lang": "id", "hl": "id", "ceid": "ID:id", "regions": [["JK", "Jakarta"], ["JB", "Jawa Barat"], ["JT", "Jawa Tengah"], ["JI", "Jawa Timur"], ["BA", "Bali"], ["SU", "Sumatera Utara"], ["SN", "Sulawesi Selatan"], ["BT", "Banten"]]}, "IE": {"lang": "en", "hl": "en-IE", "ceid": "IE:en", "regions": [["D", "Dublin"], ["C", "Cork"], ["G", "Galway"], ["L", "Limerick"], ["W", "Waterford"], ["KY", "Kerry"], ["DL", "Donegal"]]}, "IL": {"lang": "he", "hl": "he", "ceid": "IL:he", "regions": [["JM", "ירושלים"], ["TA", "תל אביב"], ["HA", "חיפה"], ["BS", "באר שבע"], ["AS", "אשדוד"], ["NT", "נתניה"], ["EI", "אילת"]]}, "KE": {"lang": "en", "hl": "en-KE", "ceid": "KE:en", "regions": [["NBO", "Nairobi"], ["MBA", "Mombasa"], ["KIS", "Kisumu"], ["NAK", "Nakuru"], ["ELD", "Eldoret"], ["KIA", "Kiambu"], ["MAC", "Machakos"], ["38", "Siaya"], ["24", "Mandera"], ["10", "Kajiado"], ["39", "Taita/Taveta"], ["25", "Marsabit"], ["11", "Kakamega"], ["40", "Tana River"], ["26", "Meru"], ["12", "Kericho"], ["41", "Tharaka-Nithi"], ["27", "Migori"], ["42", "Trans Nzoia"], ["14", "Kilifi"], ["43", "Turkana"], ["29", "Murang\'a"], ["01", "Baringo"], ["15", "Kirinyaga"], ["44", "Uasin Gishu"], ["30", "Nairobi City"], ["16", "Kisii"], ["02", "Bomet"], ["45", "Vihiga"], ["03", "Bungoma"], ["46", "Wajir"], ["32", "Nandi"], ["18", "Kitui"], ["04", "Busia"], ["47", "West Pokot"], ["33", "Narok"], ["19", "Kwale"], ["05", "Elgeyo/Marakwet"], ["34", "Nyamira"], ["20", "Laikipia"], ["06", "Embu"], ["35", "Nyandarua"], ["21", "Lamu"], ["07", "Garissa"], ["36", "Nyeri"], ["08", "Homa Bay"], ["37", "Samburu"], ["23", "Makueni"], ["09", "Isiolo"]]}, "LB": {"lang": "ar", "hl": "ar", "ceid": "LB:ar", "regions": [["BEY", "بيروت"], ["TRI", "طرابلس"], ["SAI", "صيدا"], ["TYR", "صور"], ["BEQ", "البقاع"], ["JL", "جبل لبنان"], ["NAB", "النبطية"], ["AS", "Ash Shimāl"], ["JA", "Al Janūb"], ["BA", "Bayrūt"], ["JL", "Jabal Lubnān"], ["BH", "B‘alabak-Al Hirmil"], ["AK", "‘Akkār"], ["NA", "An Nabaţīyah"], ["BI", "Al Biqā‘"]]}, "LT": {"lang": "lt", "hl": "lt", "ceid": "LT:lt", "regions": [["VL", "Vilnius"], ["KU", "Kaunas"], ["KL", "Klaipėda"], ["SA", "Šiauliai"], ["PN", "Panevėžys"], ["AL", "Alytus"], ["PN", "Panevėžio apskritis"], ["SA", "Šiaulių apskritis"], ["TA", "Tauragės apskritis"], ["TE", "Telšių apskritis"], ["UT", "Utenos apskritis"], ["VL", "Vilniaus apskritis"], ["AL", "Alytaus apskritis"], ["KL", "Klaipėdos apskritis"], ["KU", "Kauno apskritis"], ["MR", "Marijampolės apskritis"]]}, "LV": {"lang": "lv", "hl": "lv", "ceid": "LV:lv", "regions": [["RIX", "Rīga"], ["DGP", "Daugavpils"], ["LPX", "Liepāja"], ["JEL", "Jelgava"], ["JUR", "Jūrmala"], ["VEN", "Ventspils"]]}, "MA": {"lang": "fr", "hl": "fr", "ceid": "MA:fr", "regions": [["CAS", "Casablanca"], ["RBA", "Rabat"], ["RAK", "Marrakech"], ["FES", "Fès"], ["TNG", "Tanger"], ["AGA", "Agadir"], ["OUJ", "Oujda"], ["01", "Tanger-Tétouan-Al Hoceïma"], ["02", "L\'Oriental"], ["03", "Fès-Meknès"], ["04", "Rabat-Salé-Kénitra"], ["05", "Béni Mellal-Khénifra"], ["06", "Casablanca-Settat"], ["07", "Marrakech-Safi"], ["08", "Drâa-Tafilalet"], ["09", "Souss-Massa"], ["10", "Guelmim-Oued Noun"], ["11", "Laâyoune-Sakia El Hamra"], ["12", "Dakhla-Oued Ed-Dahab"]]}, "MX": {"lang": "es", "hl": "es-419", "ceid": "MX:es-419", "regions": [["CMX", "Ciudad de México"], ["JAL", "Jalisco"], ["NLE", "Nuevo León"], ["MEX", "Estado de México"], ["PUE", "Puebla"], ["VER", "Veracruz"], ["YUC", "Yucatán"], ["BC", "Baja California"], ["CHH", "Chihuahua"], ["OAX", "Oaxaca"], ["CHP", "Chiapas"], ["QUE", "Querétaro"], ["COA", "Coahuila de Zaragoza"], ["ROO", "Quintana Roo"], ["COL", "Colima"], ["SIN", "Sinaloa"], ["DUR", "Durango"], ["SLP", "San Luis Potosí"], ["GRO", "Guerrero"], ["SON", "Sonora"], ["GUA", "Guanajuato"], ["TAB", "Tabasco"], ["HID", "Hidalgo"], ["TAM", "Tamaulipas"], ["TLA", "Tlaxcala"], ["AGU", "Aguascalientes"], ["MEX", "México"], ["VER", "Veracruz de Ignacio de la Llave"], ["MIC", "Michoacán de Ocampo"], ["MOR", "Morelos"], ["BCS", "Baja California Sur"], ["ZAC", "Zacatecas"], ["NAY", "Nayarit"], ["CAM", "Campeche"]]}, "NA": {"lang": "en", "hl": "en-NA", "ceid": "NA:en", "regions": [["WDH", "Windhoek"], ["WVB", "Walvis Bay"], ["SWP", "Swakopmund"], ["OSH", "Oshakati"], ["RUN", "Rundu"], ["KAT", "Katima Mulilo"], ["OD", "Otjozondjupa"], ["ER", "Erongo"], ["OT", "Oshikoto"], ["KH", "Khomas"], ["OH", "Omaheke"], ["HA", "Hardap"], ["OW", "Ohangwena"], ["KU", "Kunene"], ["CA", "Zambezi"], ["KA", "//Karas"], ["ON", "Oshana"], ["KW", "Kavango West"], ["OS", "Omusati"], ["KE", "Kavango East"]]}, "NG": {"lang": "en", "hl": "en-NG", "ceid": "NG:en", "regions": [["LA", "Lagos"], ["FC", "Abuja"], ["KN", "Kano"], ["RI", "Rivers State"], ["OY", "Oyo State"], ["KD", "Kaduna"], ["EN", "Enugu"], ["AN", "Anambra"], ["BO", "Borno"], ["YO", "Yobe"], ["KO", "Kogi"], ["BY", "Bayelsa"], ["ZA", "Zamfara"], ["KT", "Katsina"], ["CR", "Cross River"], ["KW", "Kwara"], ["DE", "Delta"], ["EB", "Ebonyi"], ["NA", "Nasarawa"], ["ED", "Edo"], ["NI", "Niger"], ["EK", "Ekiti"], ["OG", "Ogun"], ["AB", "Abia"], ["ON", "Ondo"], ["FC", "Abuja Federal Capital Territory"], ["OS", "Osun"], ["GO", "Gombe"], ["AD", "Adamawa"], ["OY", "Oyo"], ["IM", "Imo"], ["AK", "Akwa Ibom"], ["PL", "Plateau"], ["JI", "Jigawa"], ["RI", "Rivers"], ["BA", "Bauchi"], ["SO", "Sokoto"], ["KE", "Kebbi"], ["BE", "Benue"], ["TA", "Taraba"]]}, "NO": {"lang": "no", "hl": "no", "ceid": "NO:no", "regions": [["OSL", "Oslo"], ["BGO", "Bergen"], ["TRD", "Trondheim"], ["SVG", "Stavanger"], ["TOS", "Tromsø"], ["KRS", "Kristiansand"], ["AKH", "Akershus"], ["38", "Vestfold og Telemark"], ["11", "Rogaland"], ["54", "Troms og Finnmark"], ["22", "Jan Mayen"], ["42", "Agder"], ["15", "Møre og Romsdal"], ["30", "Viken"], ["46", "Vestland"], ["18", "Nordland"], ["34", "Innlandet"], ["50", "Trøndelag"], ["21", "Svalbard"]]}, "PE": {"lang": "es", "hl": "es-419", "ceid": "PE:es-419", "regions": [["LIM", "Lima"], ["ARE", "Arequipa"], ["CUS", "Cusco"], ["LAL", "La Libertad"], ["PIU", "Piura"], ["LAM", "Lambayeque"], ["JUN", "Junín"], ["AMA", "Amazonas"], ["LMA", "Municipalidad Metropolitana de Lima"], ["ANC", "Ancash"], ["LOR", "Loreto"], ["APU", "Apurímac"], ["MDD", "Madre de Dios"], ["MOQ", "Moquegua"], ["AYA", "Ayacucho"], ["PAS", "Pasco"], ["CAJ", "Cajamarca"], ["CAL", "El Callao"], ["PUN", "Puno"], ["SAM", "San Martín"], ["HUC", "Huánuco"], ["TAC", "Tacna"], ["HUV", "Huancavelica"], ["TUM", "Tumbes"], ["ICA", "Ica"], ["UCA", "Ucayali"]]}, "PH": {"lang": "en", "hl": "en-PH", "ceid": "PH:en", "regions": [["NCR", "Metro Manila"], ["CEB", "Cebu"], ["DAV", "Davao"], ["QC", "Quezon City"], ["ILO", "Iloilo"], ["PAM", "Pampanga"], ["BAG", "Baguio"], ["00", "National Capital Region"], ["01", "Ilocos"], ["02", "Cagayan Valley"], ["03", "Central Luzon"], ["05", "Bicol"], ["06", "Western Visayas"], ["07", "Central Visayas"], ["08", "Eastern Visayas"], ["09", "Zamboanga Peninsula"], ["10", "Northern Mindanao"], ["12", "Soccsksargen"], ["13", "Caraga"], ["14", "Autonomous Region in Muslim Mindanao"], ["15", "Cordillera Administrative Region"], ["40", "Calabarzon"], ["41", "Mimaropa"]]}, "PK": {"lang": "en", "hl": "en-PK", "ceid": "PK:en", "regions": [["PB", "Punjab"], ["SD", "Sindh"], ["KP", "Khyber Pakhtunkhwa"], ["BA", "Balochistan"], ["IS", "Islamabad"], ["KHI", "Karachi"], ["LHE", "Lahore"]]}, "PL": {"lang": "pl", "hl": "pl", "ceid": "PL:pl", "regions": [["WAW", "Warszawa"], ["KRK", "Kraków"], ["WRO", "Wrocław"], ["POZ", "Poznań"], ["GDN", "Gdańsk"], ["LOD", "Łódź"], ["KAT", "Katowice"], ["SZZ", "Szczecin"], ["04", "Kujawsko-Pomorskie"], ["26", "Świętokrzyskie"], ["12", "Małopolskie"], ["20", "Podlaskie"], ["06", "Lubelskie"], ["28", "Warmińsko-Mazurskie"], ["14", "Mazowieckie"], ["22", "Pomorskie"], ["08", "Lubuskie"], ["02", "Dolnośląskie"], ["30", "Wielkopolskie"], ["16", "Opolskie"], ["24", "Śląskie"], ["10", "Łódzkie"], ["32", "Zachodniopomorskie"], ["18", "Podkarpackie"]]}, "PT": {"lang": "pt", "hl": "pt-PT", "ceid": "PT:pt-150", "regions": [["LIS", "Lisboa"], ["POR", "Porto"], ["BRG", "Braga"], ["COI", "Coimbra"], ["FAR", "Faro"], ["MAD", "Madeira"], ["ACO", "Açores"], ["SET", "Setúbal"], ["09", "Guarda"], ["10", "Leiria"], ["12", "Portalegre"], ["14", "Santarém"], ["01", "Aveiro"], ["16", "Viana do Castelo"], ["02", "Beja"], ["17", "Vila Real"], ["18", "Viseu"], ["04", "Bragança"], ["20", "Região Autónoma dos Açores"], ["05", "Castelo Branco"], ["30", "Região Autónoma da Madeira"], ["07", "Évora"]]}, "RO": {"lang": "ro", "hl": "ro", "ceid": "RO:ro", "regions": [["B", "București"], ["CJ", "Cluj"], ["IS", "Iași"], ["TM", "Timișoara"], ["CT", "Constanța"], ["BV", "Brașov"], ["DJ", "Craiova"], ["NT", "Neamț"], ["CV", "Covasna"], ["AG", "Argeș"], ["OT", "Olt"], ["DB", "Dâmbovița"], ["AR", "Arad"], ["PH", "Prahova"], ["DJ", "Dolj"], ["SB", "Sibiu"], ["BC", "Bacău"], ["GJ", "Gorj"], ["SJ", "Sălaj"], ["GL", "Galați"], ["BH", "Bihor"], ["SM", "Satu Mare"], ["GR", "Giurgiu"], ["BN", "Bistrița-Năsăud"], ["SV", "Suceava"], ["HD", "Hunedoara"], ["BR", "Brăila"], ["TL", "Tulcea"], ["HR", "Harghita"], ["BT", "Botoșani"], ["TM", "Timiș"], ["IF", "Ilfov"], ["TR", "Teleorman"], ["IL", "Ialomița"], ["BZ", "Buzău"], ["VL", "Vâlcea"], ["VN", "Vrancea"], ["MH", "Mehedinți"], ["CL", "Călărași"], ["VS", "Vaslui"], ["MM", "Maramureș"], ["CS", "Caraș-Severin"], ["MS", "Mureș"], ["AB", "Alba"]]}, "RS": {"lang": "sr", "hl": "sr", "ceid": "RS:sr", "regions": [["BEG", "Београд"], ["NS", "Нови Сад"], ["NI", "Ниш"], ["KG", "Крагујевац"], ["SU", "Суботица"], ["VO", "Војводина"], ["15", "Zaječarski okrug"], ["KM", "Kosovo-Metohija"], ["16", "Zlatiborski okrug"], ["VO", "Vojvodina"], ["17", "Moravički okrug"], ["18", "Raški okrug"], ["19", "Rasinski okrug"], ["20", "Nišavski okrug"], ["21", "Toplički okrug"], ["22", "Pirotski okrug"], ["08", "Mačvanski okrug"], ["23", "Jablanički okrug"], ["09", "Kolubarski okrug"], ["24", "Pčinjski okrug"], ["10", "Podunavski okrug"], ["11", "Braničevski okrug"], ["12", "Šumadijski okrug"], ["13", "Pomoravski okrug"], ["00", "Beograd"], ["14", "Borski okrug"]]}, "SE": {"lang": "sv", "hl": "sv", "ceid": "SE:sv", "regions": [["STO", "Stockholm"], ["GOT", "Göteborg"], ["MMA", "Malmö"], ["UPP", "Uppsala"], ["SKA", "Skåne"], ["NBO", "Norrbotten"], ["OGO", "Östergötland"], ["K", "Blekinge län"], ["M", "Skåne län"], ["N", "Hallands län"], ["O", "Västra Götalands län"], ["S", "Värmlands län"], ["AB", "Stockholms län"], ["T", "Örebro län"], ["AC", "Västerbottens län"], ["U", "Västmanlands län"], ["BD", "Norrbottens län"], ["W", "Dalarnas län"], ["C", "Uppsala län"], ["X", "Gävleborgs län"], ["D", "Södermanlands län"], ["Y", "Västernorrlands län"], ["E", "Östergötlands län"], ["Z", "Jämtlands län"], ["F", "Jönköpings län"], ["G", "Kronobergs län"], ["H", "Kalmar län"], ["I", "Gotlands län"]]}, "SI": {"lang": "sl", "hl": "sl", "ceid": "SI:sl", "regions": [["LJU", "Ljubljana"], ["MAR", "Maribor"], ["CEL", "Celje"], ["KRA", "Kranj"], ["KOP", "Koper"], ["NME", "Novo mesto"]]}, "SK": {"lang": "sk", "hl": "sk", "ceid": "SK:sk", "regions": [["BA", "Bratislava"], ["KE", "Košice"], ["PO", "Prešov"], ["ZA", "Žilina"], ["NR", "Nitra"], ["BB", "Banská Bystrica"], ["TT", "Trnava"], ["PV", "Prešovský kraj"], ["BL", "Bratislavský kraj"], ["TA", "Trnavský kraj"], ["KI", "Košický kraj"], ["TC", "Trenčiansky kraj"], ["NI", "Nitriansky kraj"], ["BC", "Banskobystrický kraj"], ["ZI", "Žilinský kraj"]]}, "SN": {"lang": "fr", "hl": "fr", "ceid": "SN:fr", "regions": [["DK", "Dakar"], ["TH", "Thiès"], ["TB", "Touba"], ["ZG", "Ziguinchor"], ["KL", "Kaolack"], ["MB", "Mbour"], ["SE", "Sédhiou"], ["FK", "Fatick"], ["SL", "Saint-Louis"], ["KA", "Kaffrine"], ["DB", "Diourbel"], ["LG", "Louga"], ["TC", "Tambacounda"], ["KD", "Kolda"], ["MT", "Matam"], ["KE", "Kédougou"]]}, "TH": {"lang": "th", "hl": "th", "ceid": "TH:th", "regions": [["BKK", "กรุงเทพ"], ["CNX", "เชียงใหม่"], ["HKT", "ภูเก็ต"], ["KKC", "ขอนแก่น"], ["CBI", "ชลบุรี"], ["NMA", "นครราชสีมา"], ["SKA", "สงขลา"], ["58", "Mae Hong Son"], ["60", "Nakhon Sawan"], ["61", "Uthai Thani"], ["62", "Kamphaeng Phet"], ["63", "Tak"], ["64", "Sukhothai"], ["65", "Phitsanulok"], ["66", "Phichit"], ["67", "Phetchabun"], ["70", "Ratchaburi"], ["71", "Kanchanaburi"], ["10", "Krung Thep Maha Nakhon"], ["72", "Suphan Buri"], ["11", "Samut Prakan"], ["73", "Nakhon Pathom"], ["12", "Nonthaburi"], ["74", "Samut Sakhon"], ["13", "Pathum Thani"], ["75", "Samut Songkhram"], ["14", "Phra Nakhon Si Ayutthaya"], ["76", "Phetchaburi"], ["15", "Ang Thong"], ["77", "Prachuap Khiri Khan"], ["16", "Lop Buri"], ["80", "Nakhon Si Thammarat"], ["17", "Sing Buri"], ["81", "Krabi"], ["18", "Chai Nat"], ["82", "Phangnga"], ["19", "Saraburi"], ["83", "Phuket"], ["20", "Chon Buri"], ["84", "Surat Thani"], ["21", "Rayong"], ["85", "Ranong"], ["22", "Chanthaburi"], ["86", "Chumphon"], ["23", "Trat"], ["90", "Songkhla"], ["24", "Chachoengsao"], ["91", "Satun"], ["25", "Prachin Buri"], ["92", "Trang"], ["26", "Nakhon Nayok"], ["93", "Phatthalung"], ["27", "Sa Kaeo"], ["94", "Pattani"], ["30", "Nakhon Ratchasima"], ["95", "Yala"], ["31", "Buri Ram"], ["96", "Narathiwat"], ["32", "Surin"], ["S", "Phatthaya"], ["33", "Si Sa Ket"], ["34", "Ubon Ratchathani"], ["35", "Yasothon"], ["36", "Chaiyaphum"], ["37", "Amnat Charoen"], ["38", "Bueng Kan"], ["39", "Nong Bua Lam Phu"], ["40", "Khon Kaen"], ["41", "Udon Thani"], ["42", "Loei"], ["43", "Nong Khai"], ["44", "Maha Sarakham"], ["45", "Roi Et"], ["46", "Kalasin"], ["47", "Sakon Nakhon"], ["48", "Nakhon Phanom"], ["49", "Mukdahan"], ["50", "Chiang Mai"], ["51", "Lamphun"], ["52", "Lampang"], ["53", "Uttaradit"], ["54", "Phrae"], ["55", "Nan"], ["56", "Phayao"], ["57", "Chiang Rai"]]}, "TR": {"lang": "tr", "hl": "tr", "ceid": "TR:tr", "regions": [["IST", "İstanbul"], ["ANK", "Ankara"], ["IZM", "İzmir"], ["BUR", "Bursa"], ["ANT", "Antalya"], ["ADA", "Adana"], ["KON", "Konya"], ["GAZ", "Gaziantep"], ["28", "Giresun"], ["29", "Gümüşhane"], ["30", "Hakkâri"], ["31", "Hatay"], ["32", "Isparta"], ["33", "Mersin"], ["36", "Kars"], ["37", "Kastamonu"], ["38", "Kayseri"], ["39", "Kırklareli"], ["40", "Kırşehir"], ["41", "Kocaeli"], ["43", "Kütahya"], ["44", "Malatya"], ["45", "Manisa"], ["46", "Kahramanmaraş"], ["47", "Mardin"], ["48", "Muğla"], ["49", "Muş"], ["50", "Nevşehir"], ["51", "Niğde"], ["52", "Ordu"], ["53", "Rize"], ["54", "Sakarya"], ["55", "Samsun"], ["56", "Siirt"], ["57", "Sinop"], ["58", "Sivas"], ["02", "Adıyaman"], ["59", "Tekirdağ"], ["03", "Afyonkarahisar"], ["60", "Tokat"], ["04", "Ağrı"], ["61", "Trabzon"], ["05", "Amasya"], ["62", "Tunceli"], ["63", "Şanlıurfa"], ["64", "Uşak"], ["08", "Artvin"], ["65", "Van"], ["09", "Aydın"], ["66", "Yozgat"], ["10", "Balıkesir"], ["67", "Zonguldak"], ["11", "Bilecik"], ["68", "Aksaray"], ["12", "Bingöl"], ["69", "Bayburt"], ["13", "Bitlis"], ["70", "Karaman"], ["14", "Bolu"], ["71", "Kırıkkale"], ["15", "Burdur"], ["72", "Batman"], ["73", "Şırnak"], ["17", "Çanakkale"], ["74", "Bartın"], ["18", "Çankırı"], ["75", "Ardahan"], ["19", "Çorum"], ["76", "Iğdır"], ["20", "Denizli"], ["77", "Yalova"], ["21", "Diyarbakır"], ["78", "Karabük"], ["22", "Edirne"], ["79", "Kilis"], ["23", "Elazığ"], ["80", "Osmaniye"], ["24", "Erzincan"], ["81", "Düzce"], ["25", "Erzurum"], ["26", "Eskişehir"]]}, "TW": {"lang": "zh", "hl": "zh-TW", "ceid": "TW:zh-Hant", "regions": [["TPE", "台北"], ["NWT", "新北"], ["TXG", "台中"], ["TNN", "台南"], ["KHH", "高雄"], ["TAO", "桃園"], ["HSZ", "新竹"], ["YUN", "Yunlin"], ["KEE", "Keelung"], ["KHH", "Kaohsiung"], ["KIN", "Kinmen"], ["LIE", "Lienchiang"], ["MIA", "Miaoli"], ["NAN", "Nantou"], ["NWT", "New Taipei"], ["CHA", "Changhua"], ["PEN", "Penghu"], ["PIF", "Pingtung"], ["CYI", "Chiayi"], ["TAO", "Taoyuan"], ["TNN", "Tainan"], ["HSQ", "Hsinchu"], ["TPE", "Taipei"], ["TTT", "Taitung"], ["HUA", "Hualien"], ["TXG", "Taichung"], ["ILA", "Yilan"]]}, "TZ": {"lang": "en", "hl": "en-TZ", "ceid": "TZ:en", "regions": [["DAR", "Dar es Salaam"], ["DOD", "Dodoma"], ["ARU", "Arusha"], ["MWZ", "Mwanza"], ["ZNZ", "Zanzibar"], ["MBY", "Mbeya"], ["TGA", "Tanga"], ["28", "Katavi"], ["29", "Njombe"], ["15", "Zanzibar West"], ["30", "Simiyu"], ["16", "Morogoro"], ["31", "Songwe"], ["17", "Mtwara"], ["04", "Iringa"], ["19", "Coast"], ["05", "Kagera"], ["20", "Rukwa"], ["06", "Pemba North"], ["21", "Ruvuma"], ["07", "Zanzibar North"], ["22", "Shinyanga"], ["08", "Kigoma"], ["23", "Singida"], ["09", "Kilimanjaro"], ["24", "Tabora"], ["10", "Pemba South"], ["11", "Zanzibar South"], ["26", "Manyara"], ["12", "Lindi"], ["27", "Geita"], ["13", "Mara"]]}, "UA": {"lang": "uk", "hl": "uk", "ceid": "UA:uk", "regions": [["KYV", "Київ"], ["KHR", "Харків"], ["ODS", "Одеса"], ["LVV", "Львів"], ["DNP", "Дніпро"], ["ZPR", "Запоріжжя"], ["KHS", "Херсон"], ["71", "Cherkaska oblast"], ["32", "Kyivska oblast"], ["74", "Chernihivska oblast"], ["35", "Kirovohradska oblast"], ["77", "Chernivetska oblast"], ["40", "Sevastopol"], ["43", "Avtonomna Respublika Krym"], ["05", "Vinnytska oblast"], ["46", "Lvivska oblast"], ["48", "Mykolaivska oblast"], ["07", "Volynska oblast"], ["51", "Odeska oblast"], ["09", "Luhanska oblast"], ["53", "Poltavska oblast"], ["12", "Dnipropetrovska oblast"], ["56", "Rivnenska oblast"], ["14", "Donetska oblast"], ["59", "Sumska oblast"], ["18", "Zhytomyrska oblast"], ["61", "Ternopilska oblast"], ["21", "Zakarpatska oblast"], ["63", "Kharkivska oblast"], ["23", "Zaporizka oblast"], ["65", "Khersonska oblast"], ["26", "Ivano-Frankivska oblast"], ["68", "Khmelnytska oblast"], ["30", "Kyiv"]]}, "UG": {"lang": "en", "hl": "en-UG", "ceid": "UG:en", "regions": [["KLA", "Kampala"], ["EBB", "Entebbe"], ["GUL", "Gulu"], ["JIN", "Jinja"], ["MBR", "Mbarara"], ["MBL", "Mbale"], ["WAK", "Wakiso"]]}, "VE": {"lang": "es", "hl": "es-419", "ceid": "VE:es-419", "regions": [["CCS", "Caracas"], ["ZUL", "Zulia"], ["CAR", "Carabobo"], ["LAR", "Lara"], ["ANZ", "Anzoátegui"], ["MER", "Mérida"], ["TAC", "Táchira"], ["W", "Dependencias Federales"], ["H", "Cojedes"], ["X", "La Guaira"], ["I", "Falcón"], ["Y", "Delta Amacuro"], ["J", "Guárico"], ["Z", "Amazonas"], ["M", "Miranda"], ["N", "Monagas"], ["O", "Nueva Esparta"], ["A", "Distrito Capital"], ["P", "Portuguesa"], ["R", "Sucre"], ["C", "Apure"], ["D", "Aragua"], ["T", "Trujillo"], ["E", "Barinas"], ["U", "Yaracuy"], ["F", "Bolívar"]]}, "VN": {"lang": "vi", "hl": "vi", "ceid": "VN:vi", "regions": [["HN", "Hà Nội"], ["SG", "TP Hồ Chí Minh"], ["DN", "Đà Nẵng"], ["HP", "Hải Phòng"], ["CT", "Cần Thơ"], ["KH", "Khánh Hòa"], ["QN", "Quảng Ninh"], ["67", "Nam Định"], ["49", "Vĩnh Long"], ["32", "Phú Yên"], ["14", "Hòa Bình"], ["68", "Phú Thọ"], ["50", "Bến Tre"], ["33", "Đắk Lắk"], ["18", "Ninh Bình"], ["69", "Thái Nguyên"], ["51", "Trà Vinh"], ["20", "Thái Bình"], ["70", "Vĩnh Phúc"], ["52", "Sóc Trăng"], ["35", "Lâm Đồng"], ["21", "Thanh Hóa"], ["71", "Điện Biên"], ["53", "Bắc Kạn"], ["36", "Ninh Thuận"], ["22", "Nghệ An"], ["72", "Đắk Nông"], ["01", "Lai Châu"], ["54", "Bắc Giang"], ["37", "Tây Ninh"], ["23", "Hà Tĩnh"], ["73", "Hậu Giang"], ["55", "Bạc Liêu"], ["39", "Đồng Nai"], ["24", "Quảng Bình"], ["02", "Lào Cai"], ["56", "Bắc Ninh"], ["40", "Bình Thuận"], ["25", "Quảng Trị"], ["03", "Hà Giang"], ["57", "Bình Dương"], ["41", "Long An"], ["26", "Thừa Thiên-Huế"], ["04", "Cao Bằng"], ["58", "Bình Phước"], ["43", "Bà Rịa - Vũng Tàu"], ["27", "Quảng Nam"], ["05", "Sơn La"], ["59", "Cà Mau"], ["44", "An Giang"], ["28", "Kon Tum"], ["06", "Yên Bái"], ["SG", "Hồ Chí Minh"], ["61", "Hải Dương"], ["45", "Đồng Tháp"], ["29", "Quảng Ngãi"], ["07", "Tuyên Quang"], ["63", "Hà Nam"], ["46", "Tiền Giang"], ["30", "Gia Lai"], ["09", "Lạng Sơn"], ["66", "Hưng Yên"], ["47", "Kiến Giang"], ["31", "Bình Định"]]}, "ZW": {"lang": "en", "hl": "en-ZW", "ceid": "ZW:en", "regions": [["HRE", "Harare"], ["BYO", "Bulawayo"], ["MUT", "Mutare"], ["GWE", "Gweru"], ["MVZ", "Masvingo"], ["VFA", "Victoria Falls"], ["MN", "Matabeleland North"], ["MC", "Mashonaland Central"], ["MS", "Matabeleland South"], ["ME", "Mashonaland East"], ["MI", "Midlands"], ["MW", "Mashonaland West"], ["MA", "Manicaland"]]}, "IN": {"lang": "hi", "hl": "hi", "ceid": "IN:hi", "regions": [["AP", "ఆంధ్రప్రదేశ్", "te"], ["TS", "తెలంగాణ", "te"], ["TN", "தமிழ்நாடு", "ta"], ["KA", "ಕರ್ನಾಟಕ", "kn"], ["KL", "കേരളം", "ml"], ["MH", "महाराष्ट्र", "mr"], ["GJ", "ગુજરાત", "gu"], ["WB", "পশ্চিমবঙ্গ", "bn"], ["TR", "ত্রিপুরা", "bn"], ["UP", "उत्तर प्रदेश", "hi"], ["BR", "बिहार", "hi"], ["MP", "मध्य प्रदेश", "hi"], ["RJ", "राजस्थान", "hi"], ["HR", "हरियाणा", "hi"], ["DL", "दिल्ली", "hi"], ["UK", "उत्तराखंड", "hi"], ["HP", "हिमाचल प्रदेश", "hi"], ["JH", "झारखंड", "hi"], ["CG", "छत्तीसगढ़", "hi"], ["CH", "चंडीगढ़", "hi"], ["JK", "जम्मू कश्मीर", "hi"], ["LA", "लद्दाख", "hi"], ["PB", "ਪੰਜਾਬ", "pa"], ["OD", "Odisha", "en"], ["AS", "Assam", "en"], ["GA", "Goa", "en"], ["MN", "Manipur", "en"], ["ML", "Meghalaya", "en"], ["MZ", "Mizoram", "en"], ["NL", "Nagaland", "en"], ["AR", "Arunachal Pradesh", "en"], ["SK", "Sikkim", "en"], ["PY", "Puducherry", "en"], ["AN", "Andaman Nicobar", "en"], ["DN", "Dadra Nagar Haveli Daman Diu", "en"], ["LD", "Lakshadweep", "en"]]}}')


# 2026-12-30 (owner: "hero images instant ga ravali but anni real ga vundali"): hero slides are Google News
# items with no image_url, so the Worker proxied /api/news/img?u=<google link> on demand (6-13 s cold,
# mostly generic card/placeholder). Resolve the REAL publisher photo here, at generation time: decode the
# Google News link -> publisher page -> og:image -> validate size/dimensions -> store direct image_url in
# hero/<CC>.json. The browser then loads the publisher CDN photo directly (instant, real). Slides whose
# photo cannot be verified are dropped when enough verified slides remain for that country.
# 2026-12-30: NP/LK are Phase-1 countries but had no hero regions (hero/NP.json + hero/LK.json 404,
# so selecting Nepal/Sri Lanka showed no hero photos at all). Add their provinces like other countries.
HERO_REGIONS.setdefault("NP", {"lang": "ne", "hl": "ne", "ceid": "NP:ne", "regions": [
    ["KOS", "Koshi Province"], ["MAD", "Madhesh Province"], ["BAG", "Bagmati Province"],
    ["GAN", "Gandaki Province"], ["LUM", "Lumbini Province"], ["KAR", "Karnali Province"],
    ["SUD", "Sudurpashchim Province"]]})
HERO_REGIONS.setdefault("LK", {"lang": "en", "hl": "en-LK", "ceid": "LK:en", "regions": [
    ["WP", "Western Province Sri Lanka"], ["CP", "Central Province Sri Lanka"],
    ["SP", "Southern Province Sri Lanka"], ["NP", "Northern Province Sri Lanka"],
    ["EP", "Eastern Province Sri Lanka"], ["NWP", "North Western Province Sri Lanka"],
    ["NCP", "North Central Province Sri Lanka"], ["UVA", "Uva Province Sri Lanka"],
    ["SAB", "Sabaragamuwa Province Sri Lanka"]]})
# Phase 3 batch 3 (2026-12-31): hero regions for 30 more countries (102 total);
# same region codes/search names as worker HERO_REGIONS (bbnb-news index.mjs).
HERO_REGIONS.setdefault("QA", {"lang": "ar", "hl": "ar", "ceid": "QA:ar", "regions": [["DA", "Doha Qatar"], ["RA", "Al Rayyan"], ["WA", "Al Wakrah"], ["KH", "Al Khor"], ["ZA", "Lusail Qatar"], ["SH", "Al Sheehaniya"]]})
HERO_REGIONS.setdefault("KW", {"lang": "ar", "hl": "ar", "ceid": "KW:ar", "regions": [["KU", "Kuwait City"], ["HA", "Hawalli Kuwait"], ["FA", "Farwaniya"], ["AH", "Ahmadi Kuwait"], ["JA", "Jahra Kuwait"], ["MU", "Mubarak Al-Kabeer"]]})
HERO_REGIONS.setdefault("OM", {"lang": "ar", "hl": "ar", "ceid": "OM:ar", "regions": [["MS", "Muscat Oman"], ["ZF", "Salalah Oman"], ["BN", "Sohar Oman"], ["DA", "Nizwa Oman"], ["SH", "Sur Oman"], ["MU", "Khasab Oman"]]})
HERO_REGIONS.setdefault("BH", {"lang": "ar", "hl": "ar", "ceid": "BH:ar", "regions": [["CA", "Manama Bahrain"], ["MU", "Muharraq Bahrain"], ["NO", "Northern Governorate Bahrain"], ["SO", "Southern Governorate Bahrain"], ["CA2", "Riffa Bahrain"], ["MU2", "Hidd Bahrain"]]})
HERO_REGIONS.setdefault("IQ", {"lang": "ar", "hl": "ar", "ceid": "IQ:ar", "regions": [["BG", "Baghdad Iraq"], ["BA", "Basra Iraq"], ["ER", "Erbil Iraq"], ["NI", "Mosul Iraq"], ["SU", "Sulaymaniyah"], ["NA", "Najaf Iraq"], ["KI", "Kirkuk Iraq"]]})
HERO_REGIONS.setdefault("JO", {"lang": "ar", "hl": "ar", "ceid": "JO:ar", "regions": [["AM", "Amman Jordan"], ["IR", "Irbid Jordan"], ["ZA", "Zarqa Jordan"], ["AQ", "Aqaba Jordan"], ["KA", "Karak Jordan"], ["BA", "Salt Jordan"]]})
HERO_REGIONS.setdefault("DZ", {"lang": "ar", "hl": "ar", "ceid": "DZ:ar", "regions": [["16", "Alger Algerie"], ["31", "Oran Algerie"], ["25", "Constantine Algerie"], ["23", "Annaba Algerie"], ["19", "Setif Algerie"], ["06", "Bejaia Algerie"], ["15", "Tizi Ouzou"]]})
HERO_REGIONS.setdefault("TN", {"lang": "ar", "hl": "ar", "ceid": "TN:ar", "regions": [["TU", "Tunis Tunisie"], ["SF", "Sfax Tunisie"], ["SO", "Sousse Tunisie"], ["NA", "Nabeul Tunisie"], ["BI", "Bizerte Tunisie"], ["GA", "Gabes Tunisie"]]})
HERO_REGIONS.setdefault("AO", {"lang": "pt", "hl": "pt-PT", "ceid": "AO:pt-150", "regions": [["LUA", "Luanda Angola"], ["BGO", "Benguela Angola"], ["HUI", "Lubango Angola"], ["HUA", "Huambo Angola"], ["CAB", "Cabinda Angola"], ["MAL", "Malanje Angola"]]})
HERO_REGIONS.setdefault("MZ", {"lang": "pt", "hl": "pt-PT", "ceid": "MZ:pt-150", "regions": [["MPM", "Maputo Mocambique"], ["SOF", "Beira Mocambique"], ["NAM", "Nampula Mocambique"], ["CAB", "Cabo Delgado Mocambique"], ["ZAM", "Quelimane Mocambique"], ["TET", "Tete Mocambique"]]})
HERO_REGIONS.setdefault("ZM", {"lang": "en", "hl": "en-ZM", "ceid": "ZM:en", "regions": [["LUS", "Lusaka Zambia"], ["COP", "Kitwe Zambia"], ["COP2", "Ndola Zambia"], ["SOU", "Livingstone Zambia"], ["EAS", "Chipata Zambia"], ["CEN", "Kabwe Zambia"]]})
HERO_REGIONS.setdefault("CI", {"lang": "fr", "hl": "fr", "ceid": "CI:fr", "regions": [["ABJ", "Abidjan Cote d'Ivoire"], ["YAM", "Yamoussoukro"], ["BAS", "San Pedro Cote d'Ivoire"], ["SAV", "Korhogo Cote d'Ivoire"], ["VAL", "Bouake Cote d'Ivoire"], ["MON", "Man Cote d'Ivoire"]]})
HERO_REGIONS.setdefault("MM", {"lang": "my", "hl": "my", "ceid": "MM:my", "regions": [["YGN", "Yangon Myanmar"], ["MDY", "Mandalay Myanmar"], ["NPT", "Naypyidaw Myanmar"], ["SHN", "Shan State Myanmar"], ["RKH", "Rakhine Myanmar"], ["KCN", "Kachin Myanmar"]]})
HERO_REGIONS.setdefault("KH", {"lang": "km", "hl": "km", "ceid": "KH:km", "regions": [["PP", "Phnom Penh Cambodia"], ["SR", "Siem Reap Cambodia"], ["BB", "Battambang Cambodia"], ["SH", "Sihanoukville Cambodia"], ["KC", "Kampong Cham Cambodia"], ["KP", "Kampot Cambodia"]]})
HERO_REGIONS.setdefault("AF", {"lang": "fa", "hl": "fa", "ceid": "AF:fa", "regions": [["KAB", "Kabul Afghanistan"], ["HER", "Herat Afghanistan"], ["KAN", "Kandahar Afghanistan"], ["BAL", "Mazar-i-Sharif Afghanistan"], ["NAN", "Jalalabad Afghanistan"], ["KUN", "Kunduz Afghanistan"]]})
HERO_REGIONS.setdefault("KZ", {"lang": "kk", "hl": "kk", "ceid": "KZ:kk", "regions": [["ALA", "Almaty Kazakhstan"], ["AST", "Astana Kazakhstan"], ["SHY", "Shymkent Kazakhstan"], ["KAR", "Karaganda Kazakhstan"], ["ATY", "Atyrau Kazakhstan"], ["AKT", "Aktobe Kazakhstan"]]})
HERO_REGIONS.setdefault("UZ", {"lang": "uz", "hl": "uz", "ceid": "UZ:uz", "regions": [["TAS", "Tashkent Uzbekistan"], ["SAM", "Samarkand Uzbekistan"], ["BUK", "Bukhara Uzbekistan"], ["FER", "Fergana Uzbekistan"], ["AND", "Andijan Uzbekistan"], ["NAM", "Namangan Uzbekistan"]]})
HERO_REGIONS.setdefault("DK", {"lang": "da", "hl": "da", "ceid": "DK:da", "regions": [["CAP", "Kobenhavn Danmark"], ["CEN", "Aarhus Danmark"], ["NOR", "Aalborg Danmark"], ["SOU", "Odense Danmark"], ["ZEA", "Sjaelland Danmark"], ["GRE", "Nuuk Gronland"]]})
HERO_REGIONS.setdefault("FI", {"lang": "fi", "hl": "fi", "ceid": "FI:fi", "regions": [["UUS", "Helsinki Suomi"], ["PIR", "Tampere Suomi"], ["SWE", "Turku Suomi"], ["NOP", "Oulu Suomi"], ["CEN", "Jyvaskyla Suomi"], ["LAP", "Lappi Suomi"]]})
HERO_REGIONS.setdefault("HR", {"lang": "hr", "hl": "hr", "ceid": "HR:hr", "regions": [["ZAG", "Zagreb Hrvatska"], ["SPL", "Split Hrvatska"], ["PRI", "Rijeka Hrvatska"], ["OSI", "Osijek Hrvatska"], ["ZAD", "Zadar Hrvatska"], ["DUB", "Dubrovnik Hrvatska"]]})
HERO_REGIONS.setdefault("EE", {"lang": "et", "hl": "et", "ceid": "EE:et", "regions": [["HAR", "Tallinn Eesti"], ["TAR", "Tartu Eesti"], ["IDA", "Narva Eesti"], ["PAR", "Parnu Eesti"], ["LVI", "Rakvere Eesti"], ["SAA", "Saaremaa Eesti"]]})
HERO_REGIONS.setdefault("IS", {"lang": "is", "hl": "is", "ceid": "IS:is", "regions": [["CAP", "Reykjavik Island"], ["NOE", "Akureyri Island"], ["SOU2", "Sudurland Island"], ["EAS", "Austurland Island"], ["WESF", "Vestfirdir Island"], ["WES", "Vesturland Island"]]})
HERO_REGIONS.setdefault("CY", {"lang": "el", "hl": "el", "ceid": "CY:el", "regions": [["NIC", "Nicosia Cyprus"], ["LIM", "Limassol Cyprus"], ["LAR", "Larnaca Cyprus"], ["PAP", "Paphos Cyprus"], ["FAM", "Famagusta Cyprus"], ["KYR", "Kyrenia Cyprus"]]})
HERO_REGIONS.setdefault("UY", {"lang": "es", "hl": "es-419", "ceid": "UY:es-419", "regions": [["MON", "Montevideo Uruguay"], ["CAN", "Canelones Uruguay"], ["MAL", "Maldonado Uruguay"], ["SAL", "Salto Uruguay"], ["PAY", "Paysandu Uruguay"], ["RIV", "Rivera Uruguay"]]})
HERO_REGIONS.setdefault("PY", {"lang": "es", "hl": "es-419", "ceid": "PY:es-419", "regions": [["ASU", "Asuncion Paraguay"], ["CEN", "Central Paraguay"], ["ALP", "Ciudad del Este Paraguay"], ["ITA", "Encarnacion Paraguay"], ["CAA", "Caaguazu Paraguay"], ["CON", "Concepcion Paraguay"]]})
HERO_REGIONS.setdefault("EC", {"lang": "es", "hl": "es-419", "ceid": "EC:es-419", "regions": [["PIC", "Quito Ecuador"], ["GUA", "Guayaquil Ecuador"], ["AZU", "Cuenca Ecuador"], ["MAN", "Manabi Ecuador"], ["TUN", "Ambato Ecuador"], ["GAL", "Galapagos Ecuador"]]})
HERO_REGIONS.setdefault("DO", {"lang": "es", "hl": "es-419", "ceid": "DO:es-419", "regions": [["DNA", "Santo Domingo Republica Dominicana"], ["SAN", "Santiago Republica Dominicana"], ["PPL", "Puerto Plata Republica Dominicana"], ["ALT", "Punta Cana Republica Dominicana"], ["VEG", "La Vega Republica Dominicana"], ["ROM", "La Romana Republica Dominicana"]]})
HERO_REGIONS.setdefault("CR", {"lang": "es", "hl": "es-419", "ceid": "CR:es-419", "regions": [["SJO", "San Jose Costa Rica"], ["ALA", "Alajuela Costa Rica"], ["CAR", "Cartago Costa Rica"], ["HER", "Heredia Costa Rica"], ["GUA", "Guanacaste Costa Rica"], ["PUN", "Puntarenas Costa Rica"], ["LIM", "Limon Costa Rica"]]})
HERO_REGIONS.setdefault("FJ", {"lang": "en", "hl": "en-FJ", "ceid": "FJ:en", "regions": [["CEN", "Suva Fiji"], ["WES", "Nadi Fiji"], ["WES2", "Lautoka Fiji"], ["NOR", "Labasa Fiji"], ["CEN2", "Nausori Fiji"], ["EAS", "Levuka Fiji"]]})
HERO_REGIONS.setdefault("PG", {"lang": "en", "hl": "en-PG", "ceid": "PG:en", "regions": [["NCD", "Port Moresby Papua New Guinea"], ["MOR", "Lae Papua New Guinea"], ["MAD", "Madang Papua New Guinea"], ["EHI", "Goroka Papua New Guinea"], ["WHI", "Mount Hagen Papua New Guinea"], ["BOU", "Bougainville Papua New Guinea"]]})
# Phase 3 batch 4 (2026-12-31): hero regions for 30 more countries (132 total);
# same region codes/search names as worker HERO_REGIONS (bbnb-news index.mjs).
HERO_REGIONS.setdefault("YE", {"lang": "ar", "hl": "ar", "ceid": "YE:ar", "regions": [["SA", "Sanaa Yemen"], ["AD", "Aden Yemen"], ["TA", "Taiz Yemen"], ["HU", "Hodeidah Yemen"], ["HD", "Mukalla Hadhramaut"], ["MR", "Marib Yemen"]]})
HERO_REGIONS.setdefault("SY", {"lang": "ar", "hl": "ar", "ceid": "SY:ar", "regions": [["DM", "Damascus Syria"], ["AL", "Aleppo Syria"], ["HO", "Homs Syria"], ["LA", "Latakia Syria"], ["ID", "Idlib Syria"], ["RA", "Raqqa Syria"]]})
HERO_REGIONS.setdefault("IR", {"lang": "fa", "hl": "fa", "ceid": "IR:fa", "regions": [["TE", "Tehran Iran"], ["IS", "Isfahan Iran"], ["FA", "Shiraz Iran"], ["KH", "Mashhad Iran"], ["EA", "Tabriz Iran"], ["KU", "Ahvaz Iran"]]})
HERO_REGIONS.setdefault("MN", {"lang": "mn", "hl": "en-MN", "ceid": "MN:en", "regions": [["UB", "Ulaanbaatar Mongolia"], ["OR", "Erdenet Mongolia"], ["DA", "Darkhan Mongolia"], ["KHO", "Khovsgol Mongolia"], ["DOR", "Choibalsan Mongolia"], ["BAY", "Bayan-Olgii Mongolia"]]})
HERO_REGIONS.setdefault("LA", {"lang": "lo", "hl": "lo", "ceid": "LA:lo", "regions": [["VT", "Vientiane Laos"], ["LP", "Luang Prabang Laos"], ["SV", "Savannakhet Laos"], ["CH", "Pakse Champasak"], ["KH", "Thakhek Laos"], ["XI", "Xiangkhouang Laos"]]})
HERO_REGIONS.setdefault("BO", {"lang": "es", "hl": "es-419", "ceid": "BO:es-419", "regions": [["LP", "La Paz Bolivia"], ["SC", "Santa Cruz Bolivia"], ["CO", "Cochabamba Bolivia"], ["CH", "Sucre Bolivia"], ["TA", "Tarija Bolivia"], ["PO", "Potosi Bolivia"]]})
HERO_REGIONS.setdefault("GT", {"lang": "es", "hl": "es-419", "ceid": "GT:es-419", "regions": [["GU", "Guatemala City"], ["QZ", "Quetzaltenango Guatemala"], ["ES", "Escuintla Guatemala"], ["SA", "Antigua Guatemala"], ["PE", "Peten Guatemala"], ["HU", "Huehuetenango Guatemala"]]})
HERO_REGIONS.setdefault("PA", {"lang": "es", "hl": "es-419", "ceid": "PA:es-419", "regions": [["PA", "Panama City Panama"], ["CL", "Colon Panama"], ["CH", "David Chiriqui Panama"], ["VE", "Santiago Veraguas Panama"], ["HE", "Chitre Panama"], ["BO", "Bocas del Toro Panama"]]})
HERO_REGIONS.setdefault("CM", {"lang": "fr", "hl": "fr", "ceid": "CM:fr", "regions": [["CE", "Yaounde Cameroon"], ["LT", "Douala Cameroon"], ["OU", "Bafoussam Cameroon"], ["NO", "Garoua Cameroon"], ["NW", "Bamenda Cameroon"], ["SW", "Buea Cameroon"]]})
HERO_REGIONS.setdefault("MU", {"lang": "en", "hl": "en-MU", "ceid": "MU:en", "regions": [["PL", "Port Louis Mauritius"], ["PU", "Curepipe Mauritius"], ["PU2", "Quatre Bornes Mauritius"], ["RR", "Grand Baie Mauritius"], ["GP", "Mahebourg Mauritius"], ["RO", "Rodrigues Mauritius"]]})
HERO_REGIONS.setdefault("GE", {"lang": "ka", "hl": "ka", "ceid": "GE:ka", "regions": [["TB", "Tbilisi Georgia"], ["AJ", "Batumi Georgia"], ["IM", "Kutaisi Georgia"], ["KV", "Rustavi Georgia"], ["SH", "Gori Georgia"], ["KA", "Telavi Georgia"]]})
HERO_REGIONS.setdefault("AM", {"lang": "hy", "hl": "hy", "ceid": "AM:hy", "regions": [["ER", "Yerevan Armenia"], ["SHI", "Gyumri Armenia"], ["LOR", "Vanadzor Armenia"], ["ARM", "Vagharshapat Armenia"], ["TAV", "Dilijan Armenia"], ["SYU", "Goris Armenia"]]})
HERO_REGIONS.setdefault("AZ", {"lang": "az", "hl": "az", "ceid": "AZ:az", "regions": [["BA", "Baku Azerbaijan"], ["GA", "Ganja Azerbaijan"], ["SU", "Sumgait Azerbaijan"], ["NA", "Nakhchivan Azerbaijan"], ["SH", "Shaki Azerbaijan"], ["LE", "Lankaran Azerbaijan"]]})
HERO_REGIONS.setdefault("BY", {"lang": "be", "hl": "be", "ceid": "BY:be", "regions": [["MI", "Minsk Belarus"], ["BR", "Brest Belarus"], ["VI", "Vitebsk Belarus"], ["GO", "Gomel Belarus"], ["GR", "Grodno Belarus"], ["MO", "Mogilev Belarus"]]})
HERO_REGIONS.setdefault("MD", {"lang": "ro", "hl": "ro", "ceid": "MD:ro", "regions": [["CH", "Chisinau Moldova"], ["BA", "Balti Moldova"], ["GA", "Comrat Gagauzia Moldova"], ["CA", "Cahul Moldova"], ["OR", "Orhei Moldova"], ["SO", "Soroca Moldova"]]})
HERO_REGIONS.setdefault("AL", {"lang": "sq", "hl": "sq", "ceid": "AL:sq", "regions": [["TR", "Tirana Albania"], ["DU", "Durres Albania"], ["VL", "Vlore Albania"], ["SH", "Shkoder Albania"], ["EL", "Elbasan Albania"], ["KO", "Korce Albania"]]})
HERO_REGIONS.setdefault("MK", {"lang": "mk", "hl": "mk", "ceid": "MK:mk", "regions": [["SK", "Skopje North Macedonia"], ["BI", "Bitola North Macedonia"], ["KU", "Kumanovo North Macedonia"], ["TE", "Tetovo North Macedonia"], ["OH", "Ohrid North Macedonia"], ["PR", "Prilep North Macedonia"]]})
HERO_REGIONS.setdefault("BA", {"lang": "bs", "hl": "bs", "ceid": "BA:bs", "regions": [["SA", "Sarajevo Bosnia"], ["BL", "Banja Luka Bosnia"], ["TU", "Tuzla Bosnia"], ["MO", "Mostar Bosnia"], ["ZE", "Zenica Bosnia"], ["BI", "Bihac Bosnia"]]})
HERO_REGIONS.setdefault("ME", {"lang": "sr", "hl": "sr", "ceid": "ME:sr", "regions": [["PG", "Podgorica Montenegro"], ["NK", "Niksic Montenegro"], ["BR", "Bar Montenegro"], ["BD", "Budva Montenegro"], ["HN", "Herceg Novi Montenegro"], ["KO", "Kotor Montenegro"]]})
HERO_REGIONS.setdefault("MT", {"lang": "mt", "hl": "mt", "ceid": "MT:mt", "regions": [["VA", "Valletta Malta"], ["BI", "Birkirkara Malta"], ["MO", "Mosta Malta"], ["SL", "Sliema Malta"], ["GO", "Gozo Malta"], ["SP", "St Pauls Bay Malta"]]})
HERO_REGIONS.setdefault("LU", {"lang": "fr", "hl": "fr", "ceid": "LU:fr", "regions": [["LU", "Luxembourg City"], ["ES", "Esch-sur-Alzette Luxembourg"], ["DI", "Differdange Luxembourg"], ["DU", "Dudelange Luxembourg"], ["ET", "Ettelbruck Luxembourg"], ["EC", "Echternach Luxembourg"]]})
HERO_REGIONS.setdefault("HN", {"lang": "es", "hl": "es-419", "ceid": "HN:es-419", "regions": [["FM", "Tegucigalpa Honduras"], ["CO", "San Pedro Sula Honduras"], ["AT", "La Ceiba Honduras"], ["CH", "Choluteca Honduras"], ["CM", "Comayagua Honduras"], ["CP", "Copan Honduras"]]})
HERO_REGIONS.setdefault("NI", {"lang": "es", "hl": "es-419", "ceid": "NI:es-419", "regions": [["MN", "Managua Nicaragua"], ["LE", "Leon Nicaragua"], ["GR", "Granada Nicaragua"], ["MT", "Matagalpa Nicaragua"], ["ES", "Esteli Nicaragua"], ["RS", "Bluefields Nicaragua"]]})
HERO_REGIONS.setdefault("JM", {"lang": "en", "hl": "en-JM", "ceid": "JM:en", "regions": [["KI", "Kingston Jamaica"], ["SJ", "Montego Bay Jamaica"], ["SC", "Spanish Town Jamaica"], ["SC2", "Portmore Jamaica"], ["MA", "Mandeville Jamaica"], ["AN", "Ocho Rios Jamaica"]]})
HERO_REGIONS.setdefault("TT", {"lang": "en", "hl": "en-TT", "ceid": "TT:en", "regions": [["PO", "Port of Spain Trinidad"], ["SF", "San Fernando Trinidad"], ["CH", "Chaguanas Trinidad"], ["AR", "Arima Trinidad"], ["TO", "Tobago Trinidad and Tobago"], ["DM", "Diego Martin Trinidad"]]})
HERO_REGIONS.setdefault("BT", {"lang": "dz", "hl": "dz", "ceid": "BT:dz", "regions": [["TH", "Thimphu Bhutan"], ["PA", "Paro Bhutan"], ["CH", "Phuentsholing Bhutan"], ["PU", "Punakha Bhutan"], ["BU", "Bumthang Bhutan"], ["TR", "Trashigang Bhutan"]]})
HERO_REGIONS.setdefault("MV", {"lang": "dv", "hl": "dv", "ceid": "MV:dv", "regions": [["MA", "Male Maldives"], ["SE", "Addu City Maldives"], ["GN", "Fuvahmulah Maldives"], ["HD", "Kulhudhuffushi Maldives"], ["GD", "Thinadhoo Maldives"], ["LH", "Naifaru Maldives"]]})
HERO_REGIONS.setdefault("TJ", {"lang": "tg", "hl": "tg", "ceid": "TJ:tg", "regions": [["DU", "Dushanbe Tajikistan"], ["SU", "Khujand Tajikistan"], ["KH", "Kulob Tajikistan"], ["KH2", "Bokhtar Tajikistan"], ["GB", "Khorog Tajikistan"], ["SU2", "Istaravshan Tajikistan"]]})
HERO_REGIONS.setdefault("TM", {"lang": "tuk", "hl": "tk", "ceid": "TM:tk", "regions": [["AS", "Ashgabat Turkmenistan"], ["LE", "Turkmenabat Turkmenistan"], ["DA", "Dashoguz Turkmenistan"], ["MA", "Mary Turkmenistan"], ["BA", "Balkanabat Turkmenistan"], ["BA2", "Turkmenbashi Turkmenistan"]]})
HERO_REGIONS.setdefault("KG", {"lang": "ky", "hl": "ky", "ceid": "KG:ky", "regions": [["BI", "Bishkek Kyrgyzstan"], ["OS", "Osh Kyrgyzstan"], ["JA", "Jalal-Abad Kyrgyzstan"], ["IK", "Karakol Kyrgyzstan"], ["NA", "Naryn Kyrgyzstan"], ["TA", "Talas Kyrgyzstan"]]})
# Phase 3 batch 5 (2026-12-31): hero regions for 33 more countries (165 total);
# same region codes/search names as worker HERO_REGIONS (bbnb-news index.mjs).
HERO_REGIONS.setdefault("SO", {"lang": "so", "hl": "so", "ceid": "SO:so", "regions": [["BAN", "Mogadishu Somalia"], ["PL", "Garowe Somalia"], ["SL", "Hargeisa Somalia"], ["JL", "Kismayo Somalia"], ["SW", "Baidoa Somalia"], ["HS", "Beledweyne Somalia"]]})
HERO_REGIONS.setdefault("LY", {"lang": "ar", "hl": "ar", "ceid": "LY:ar", "regions": [["TR", "Tripoli Libya"], ["BE", "Benghazi Libya"], ["MI", "Misrata Libya"], ["SA", "Sabha Libya"], ["TO", "Tobruk Libya"], ["ZA", "Zawiya Libya"]]})
HERO_REGIONS.setdefault("SD", {"lang": "ar", "hl": "ar", "ceid": "SD:ar", "regions": [["KH", "Khartoum Sudan"], ["RS", "Port Sudan"], ["GZ", "Wad Madani Sudan"], ["DN", "El Fasher Sudan"], ["KS", "Kassala Sudan"], ["BN", "Damazin Sudan"]]})
HERO_REGIONS.setdefault("SS", {"lang": "en", "hl": "en-SS", "ceid": "SS:en", "regions": [["CE", "Juba South Sudan"], ["NU", "Malakal South Sudan"], ["UN", "Bentiu South Sudan"], ["JG", "Bor South Sudan"], ["LK", "Rumbek South Sudan"], ["NB", "Aweil South Sudan"]]})
HERO_REGIONS.setdefault("KP", {"lang": "ko", "hl": "en-KP", "ceid": "KP:en", "regions": [["PY", "Pyongyang North Korea"], ["HS", "Hamhung North Korea"], ["KW", "Wonsan North Korea"], ["NA", "Nampo North Korea"], ["PN", "Sinuiju North Korea"], ["RA", "Rason North Korea"]]})
HERO_REGIONS.setdefault("HT", {"lang": "ht", "hl": "ht", "ceid": "HT:ht", "regions": [["OU", "Port-au-Prince Haiti"], ["NO", "Cap-Haitien Haiti"], ["AR", "Gonaives Haiti"], ["SU", "Les Cayes Haiti"], ["CE", "Hinche Haiti"], ["GA", "Jeremie Haiti"]]})
HERO_REGIONS.setdefault("PS", {"lang": "ar", "hl": "ar", "ceid": "PS:ar", "regions": [["GZ", "Gaza Palestine"], ["WB", "Ramallah West Bank"], ["JE", "Jerusalem Palestine"], ["HE", "Hebron Palestine"], ["NA", "Nablus Palestine"], ["KH", "Khan Younis Gaza"]]})
HERO_REGIONS.setdefault("BN", {"lang": "ms", "hl": "ms-BN", "ceid": "BN:ms", "regions": [["BM", "Bandar Seri Begawan Brunei"], ["BE", "Kuala Belait Brunei"], ["TU", "Tutong Brunei"], ["TE", "Bangar Temburong Brunei"], ["BM2", "Gadong Brunei"], ["BE2", "Seria Brunei"]]})
HERO_REGIONS.setdefault("TL", {"lang": "tet", "hl": "en-TL", "ceid": "TL:en", "regions": [["DI", "Dili Timor-Leste"], ["BA", "Baucau Timor-Leste"], ["BO", "Maliana Timor-Leste"], ["ER", "Gleno Timor-Leste"], ["VI", "Viqueque Timor-Leste"], ["OE", "Oecusse Timor-Leste"]]})
HERO_REGIONS.setdefault("CD", {"lang": "fr", "hl": "fr", "ceid": "CD:fr", "regions": [["KN", "Kinshasa DR Congo"], ["HK", "Lubumbashi DR Congo"], ["NK", "Goma DR Congo"], ["SK", "Bukavu DR Congo"], ["TS", "Kisangani DR Congo"], ["KC", "Matadi DR Congo"]]})
HERO_REGIONS.setdefault("CG", {"lang": "fr", "hl": "fr", "ceid": "CG:fr", "regions": [["BZ", "Brazzaville Congo"], ["PN", "Pointe-Noire Congo"], ["NI", "Dolisie Congo"], ["PO", "Kinkala Congo"], ["CU", "Owando Congo"], ["SA", "Ouesso Congo"]]})
HERO_REGIONS.setdefault("BF", {"lang": "fr", "hl": "fr", "ceid": "BF:fr", "regions": [["CE", "Ouagadougou Burkina Faso"], ["HB", "Bobo-Dioulasso Burkina Faso"], ["BM", "Dedougou Burkina Faso"], ["ES", "Fada Ngourma Burkina Faso"], ["NO", "Ouahigouya Burkina Faso"], ["SA", "Dori Burkina Faso"]]})
HERO_REGIONS.setdefault("ML", {"lang": "fr", "hl": "fr", "ceid": "ML:fr", "regions": [["BA", "Bamako Mali"], ["SI", "Sikasso Mali"], ["KA", "Kayes Mali"], ["SE", "Segou Mali"], ["MO", "Mopti Mali"], ["GA", "Gao Mali"]]})
HERO_REGIONS.setdefault("NE", {"lang": "fr", "hl": "fr", "ceid": "NE:fr", "regions": [["NI", "Niamey Niger"], ["ZI", "Zinder Niger"], ["MA", "Maradi Niger"], ["AG", "Agadez Niger"], ["TA", "Tahoua Niger"], ["DO", "Dosso Niger"]]})
HERO_REGIONS.setdefault("TD", {"lang": "fr", "hl": "fr", "ceid": "TD:fr", "regions": [["ND", "N'Djamena Chad"], ["LE", "Doba Chad"], ["LO", "Moundou Chad"], ["OU", "Abeche Chad"], ["MC", "Sarh Chad"], ["BO", "Faya Chad"]]})
HERO_REGIONS.setdefault("TG", {"lang": "fr", "hl": "fr", "ceid": "TG:fr", "regions": [["LO", "Lome Togo"], ["PL", "Atakpame Togo"], ["KA", "Kara Togo"], ["SA", "Dapaong Togo"], ["CE", "Sokode Togo"], ["MA", "Aneho Togo"]]})
HERO_REGIONS.setdefault("BJ", {"lang": "fr", "hl": "fr", "ceid": "BJ:fr", "regions": [["LI", "Cotonou Benin"], ["AT", "Abomey-Calavi Benin"], ["OU", "Porto-Novo Benin"], ["BO", "Parakou Benin"], ["ZO", "Abomey Benin"], ["AK", "Natitingou Benin"]]})
HERO_REGIONS.setdefault("GA", {"lang": "fr", "hl": "fr", "ceid": "GA:fr", "regions": [["ES", "Libreville Gabon"], ["OM", "Port-Gentil Gabon"], ["HO", "Franceville Gabon"], ["WN", "Oyem Gabon"], ["NG", "Mouila Gabon"], ["MO", "Lambarene Gabon"]]})
HERO_REGIONS.setdefault("RW", {"lang": "rw", "hl": "rw", "ceid": "RW:rw", "regions": [["KG", "Kigali Rwanda"], ["NO", "Musanze Rwanda"], ["SO", "Huye Rwanda"], ["EA", "Rwamagana Rwanda"], ["WE", "Rubavu Rwanda"], ["SO2", "Muhanga Rwanda"]]})
HERO_REGIONS.setdefault("MW", {"lang": "en", "hl": "en-MW", "ceid": "MW:en", "regions": [["LI", "Lilongwe Malawi"], ["BL", "Blantyre Malawi"], ["MZ", "Mzuzu Malawi"], ["ZO", "Zomba Malawi"], ["MA", "Mangochi Malawi"], ["KA", "Kasungu Malawi"]]})
HERO_REGIONS.setdefault("MG", {"lang": "mg", "hl": "mg", "ceid": "MG:mg", "regions": [["AN", "Antananarivo Madagascar"], ["AT", "Toamasina Madagascar"], ["BO", "Mahajanga Madagascar"], ["DI", "Antsiranana Madagascar"], ["HM", "Fianarantsoa Madagascar"], ["AS", "Toliara Madagascar"]]})
HERO_REGIONS.setdefault("MR", {"lang": "ar", "hl": "ar", "ceid": "MR:ar", "regions": [["NK", "Nouakchott Mauritania"], ["DN", "Nouadhibou Mauritania"], ["TR", "Rosso Mauritania"], ["AS", "Kiffa Mauritania"], ["GO", "Kaedi Mauritania"], ["AD", "Atar Mauritania"]]})
HERO_REGIONS.setdefault("LR", {"lang": "en", "hl": "en-LR", "ceid": "LR:en", "regions": [["MO", "Monrovia Liberia"], ["NI", "Ganta Liberia"], ["BO", "Gbarnga Liberia"], ["GB", "Buchanan Liberia"], ["LO", "Voinjama Liberia"], ["MD", "Harper Liberia"]]})
HERO_REGIONS.setdefault("SL", {"lang": "en", "hl": "en-SL", "ceid": "SL:en", "regions": [["WA", "Freetown Sierra Leone"], ["BO", "Bo Sierra Leone"], ["KE", "Kenema Sierra Leone"], ["BM", "Makeni Sierra Leone"], ["KO", "Koidu Sierra Leone"], ["PL", "Port Loko Sierra Leone"]]})
HERO_REGIONS.setdefault("SV", {"lang": "es", "hl": "es-419", "ceid": "SV:es-419", "regions": [["SS", "San Salvador El Salvador"], ["SA", "Santa Ana El Salvador"], ["SM", "San Miguel El Salvador"], ["SO", "Sonsonate El Salvador"], ["LL", "Santa Tecla El Salvador"], ["US", "Usulutan El Salvador"]]})
HERO_REGIONS.setdefault("BZ", {"lang": "en", "hl": "en-BZ", "ceid": "BZ:en", "regions": [["BE", "Belize City Belize"], ["CA", "Belmopan Belize"], ["CA2", "San Ignacio Belize"], ["OW", "Orange Walk Belize"], ["SC", "Dangriga Belize"], ["CO", "Corozal Belize"]]})
HERO_REGIONS.setdefault("BS", {"lang": "en", "hl": "en-BS", "ceid": "BS:en", "regions": [["NP", "Nassau Bahamas"], ["GB", "Freeport Bahamas"], ["AB", "Marsh Harbour Bahamas"], ["EL", "Eleuthera Bahamas"], ["EX", "George Town Exuma Bahamas"], ["AN", "Andros Bahamas"]]})
HERO_REGIONS.setdefault("GY", {"lang": "en", "hl": "en-GY", "ceid": "GY:en", "regions": [["DM", "Georgetown Guyana"], ["EB", "New Amsterdam Guyana"], ["UD", "Linden Guyana"], ["CM", "Bartica Guyana"], ["UT", "Lethem Guyana"], ["PS", "Anna Regina Guyana"]]})
HERO_REGIONS.setdefault("SR", {"lang": "nl", "hl": "nl", "ceid": "SR:nl", "regions": [["PA", "Paramaribo Suriname"], ["NI", "Nieuw Nickerie Suriname"], ["WA", "Lelydorp Suriname"], ["CO", "Nieuw Amsterdam Suriname"], ["MA", "Albina Suriname"], ["BR", "Brokopondo Suriname"]]})
HERO_REGIONS.setdefault("SB", {"lang": "en", "hl": "en-SB", "ceid": "SB:en", "regions": [["HO", "Honiara Solomon Islands"], ["MA", "Auki Solomon Islands"], ["WE", "Gizo Solomon Islands"], ["GU", "Guadalcanal Solomon Islands"], ["IS", "Isabel Solomon Islands"], ["MU", "Kirakira Solomon Islands"]]})
HERO_REGIONS.setdefault("VU", {"lang": "bi", "hl": "en-VU", "ceid": "VU:en", "regions": [["SH", "Port Vila Vanuatu"], ["SA", "Luganville Vanuatu"], ["TA", "Tanna Vanuatu"], ["MA", "Malakula Vanuatu"], ["PE", "Pentecost Vanuatu"], ["TO", "Torres Islands Vanuatu"]]})
HERO_REGIONS.setdefault("WS", {"lang": "sm", "hl": "sm", "ceid": "WS:sm", "regions": [["TU", "Apia Samoa"], ["FA", "Salelologa Samoa"], ["AA", "Leulumoega Samoa"], ["AT", "Lalomanu Samoa"], ["GM", "Savaii Samoa"], ["PA", "Palauli Samoa"]]})
HERO_REGIONS.setdefault("TO", {"lang": "to", "hl": "to", "ceid": "TO:to", "regions": [["TT", "Nukualofa Tonga"], ["VV", "Neiafu Tonga"], ["HA", "Pangai Tonga"], ["EU", "Ohonua Tonga"], ["NI", "Niuatoputapu Tonga"], ["TT2", "Tongatapu Tonga"]]})
# Phase 3 batch 6 FINAL (2026-12-31): hero regions for last 32 countries (197 total);
# same region codes/search names as worker HERO_REGIONS (bbnb-news index.mjs).
HERO_REGIONS.setdefault("AD", {"lang": "ca", "hl": "ca", "ceid": "AD:ca", "regions": [["ALV", "Andorra la Vella Andorra"], ["EE", "Escaldes-Engordany Andorra"], ["EN", "Encamp Andorra"], ["SJ", "Sant Julia de Loria Andorra"], ["LM", "La Massana Andorra"], ["CA", "Canillo Andorra"]]})
HERO_REGIONS.setdefault("AG", {"lang": "en", "hl": "en-AG", "ceid": "AG:en", "regions": [["SJ", "St John's Antigua"], ["BA", "Codrington Barbuda"], ["SG", "Antigua and Barbuda"], ["SM", "Liberta Antigua"], ["SPH", "Willikies Antigua"], ["SP", "Falmouth Antigua"]]})
HERO_REGIONS.setdefault("BB", {"lang": "en", "hl": "en-BB", "ceid": "BB:en", "regions": [["SM", "Bridgetown Barbados"], ["CC", "Christ Church Barbados"], ["SJ", "Holetown Barbados"], ["SPH", "Six Cross Roads Barbados"], ["SA", "Bathsheba Barbados"], ["SPE", "Speightstown Barbados"]]})
HERO_REGIONS.setdefault("BI", {"lang": "rn", "hl": "fr", "ceid": "BI:fr", "regions": [["BM", "Bujumbura Burundi"], ["GI", "Gitega Burundi"], ["NG", "Ngozi Burundi"], ["MU", "Muyinga Burundi"], ["KA", "Kayanza Burundi"], ["MA", "Makamba Burundi"]]})
HERO_REGIONS.setdefault("CF", {"lang": "sg", "hl": "fr", "ceid": "CF:fr", "regions": [["BA", "Bangui Central African Republic"], ["OM", "Bimbo Central African Republic"], ["MK", "Berberati Central African Republic"], ["OU", "Bossangoa Central African Republic"], ["OA", "Bambari Central African Republic"], ["BK", "Mobaye Central African Republic"]]})
HERO_REGIONS.setdefault("CV", {"lang": "kea", "hl": "pt-PT", "ceid": "CV:pt-150", "regions": [["SA", "Praia Cabo Verde"], ["SV", "Mindelo Cabo Verde"], ["SAN", "Porto Novo Cabo Verde"], ["SL", "Espargos Sal Cabo Verde"], ["FO", "Sao Filipe Fogo Cabo Verde"], ["BV", "Sal Rei Boa Vista Cabo Verde"]]})
HERO_REGIONS.setdefault("DJ", {"lang": "fr", "hl": "fr", "ceid": "DJ:fr", "regions": [["DC", "Djibouti City"], ["AS", "Ali Sabieh Djibouti"], ["TA", "Tadjourah Djibouti"], ["DI", "Dikhil Djibouti"], ["OB", "Obock Djibouti"], ["AR", "Arta Djibouti"]]})
HERO_REGIONS.setdefault("DM", {"lang": "en", "hl": "en-DM", "ceid": "DM:en", "regions": [["SG", "Roseau Dominica"], ["SA", "Marigot Dominica"], ["SJ", "Portsmouth Dominica"], ["SD", "Castle Bruce Dominica"], ["SPA", "Grand Bay Dominica"], ["SPE", "Colihaut Dominica"]]})
HERO_REGIONS.setdefault("ER", {"lang": "ti", "hl": "en-ER", "ceid": "ER:en", "regions": [["MA", "Asmara Eritrea"], ["AN", "Keren Eritrea"], ["GB", "Barentu Eritrea"], ["SO", "Mendefera Eritrea"], ["NRS", "Massawa Eritrea"], ["SRS", "Assab Eritrea"]]})
HERO_REGIONS.setdefault("FM", {"lang": "en", "hl": "en-FM", "ceid": "FM:en", "regions": [["PO", "Palikir Pohnpei Micronesia"], ["CH", "Weno Chuuk Micronesia"], ["YA", "Colonia Yap Micronesia"], ["KO", "Tofol Kosrae Micronesia"], ["PO2", "Kolonia Pohnpei Micronesia"], ["CH2", "Chuuk Lagoon Micronesia"]]})
HERO_REGIONS.setdefault("GD", {"lang": "en", "hl": "en-GD", "ceid": "GD:en", "regions": [["SG", "St George's Grenada"], ["SA", "Grenville Grenada"], ["SD", "Grenada"], ["SJ", "Gouyave Grenada"], ["SPA", "Sauteurs Grenada"], ["CA", "Hillsborough Carriacou Grenada"]]})
HERO_REGIONS.setdefault("GM", {"lang": "en", "hl": "en-GM", "ceid": "GM:en", "regions": [["BA", "Banjul Gambia"], ["KA", "Serrekunda Gambia"], ["WC", "Brikama Gambia"], ["NB", "Kerewan Gambia"], ["CR", "Janjanbureh Gambia"], ["UR", "Basse Gambia"]]})
HERO_REGIONS.setdefault("GN", {"lang": "fr", "hl": "fr", "ceid": "GN:fr", "regions": [["CO", "Conakry Guinea"], ["KA", "Kankan Guinea"], ["KI", "Kindia Guinea"], ["LA", "Labe Guinea"], ["NZ", "Nzerekore Guinea"], ["BO", "Boke Guinea"]]})
HERO_REGIONS.setdefault("GQ", {"lang": "es", "hl": "es", "ceid": "GQ:es", "regions": [["BN", "Malabo Equatorial Guinea"], ["LI", "Bata Equatorial Guinea"], ["WN", "Mongomo Equatorial Guinea"], ["KN", "Ebebiyin Equatorial Guinea"], ["CS", "Evinayong Equatorial Guinea"], ["DJ", "Ciudad de la Paz Equatorial Guinea"]]})
HERO_REGIONS.setdefault("GW", {"lang": "pov", "hl": "pt-PT", "ceid": "GW:pt-150", "regions": [["BI", "Bissau Guinea-Bissau"], ["BA", "Bafata Guinea-Bissau"], ["GA", "Gabu Guinea-Bissau"], ["CA", "Cacheu Guinea-Bissau"], ["OI", "Mansoa Guinea-Bissau"], ["BO", "Bolama Guinea-Bissau"]]})
HERO_REGIONS.setdefault("KI", {"lang": "gil", "hl": "en-KI", "ceid": "KI:en", "regions": [["TA", "South Tarawa Kiribati"], ["KR", "Kiritimati Kiribati"], ["AB", "Abaiang Kiribati"], ["TB", "Tabiteuea Kiribati"], ["BU", "Butaritari Kiribati"], ["MA", "Marakei Kiribati"]]})
HERO_REGIONS.setdefault("KM", {"lang": "zdj", "hl": "fr", "ceid": "KM:fr", "regions": [["GC", "Moroni Comoros"], ["AN", "Mutsamudu Anjouan Comoros"], ["MO", "Fomboni Moheli Comoros"], ["GC2", "Grande Comore"], ["AN2", "Anjouan Comoros"], ["MO2", "Moheli Comoros"]]})
HERO_REGIONS.setdefault("KN", {"lang": "en", "hl": "en-KN", "ceid": "KN:en", "regions": [["SGB", "Basseterre St Kitts"], ["SPC", "Charlestown Nevis"], ["SK", "Saint Kitts and Nevis"], ["NE", "Nevis island"], ["SAS", "Sandy Point St Kitts"], ["SGG", "Gingerland Nevis"]]})
HERO_REGIONS.setdefault("LC", {"lang": "en", "hl": "en-LC", "ceid": "LC:en", "regions": [["CA", "Castries Saint Lucia"], ["GI", "Gros Islet Saint Lucia"], ["VF", "Vieux Fort Saint Lucia"], ["SO", "Soufriere Saint Lucia"], ["DE", "Dennery Saint Lucia"], ["MI", "Micoud Saint Lucia"]]})
HERO_REGIONS.setdefault("LI", {"lang": "de", "hl": "de", "ceid": "LI:de", "regions": [["VA", "Vaduz Liechtenstein"], ["SC", "Schaan Liechtenstein"], ["TR", "Triesen Liechtenstein"], ["BA", "Balzers Liechtenstein"], ["ES", "Eschen Liechtenstein"], ["MA", "Mauren Liechtenstein"]]})
HERO_REGIONS.setdefault("LS", {"lang": "st", "hl": "en-LS", "ceid": "LS:en", "regions": [["MA", "Maseru Lesotho"], ["LE", "Hlotse Lesotho"], ["BE", "Teyateyaneng Lesotho"], ["MF", "Mafeteng Lesotho"], ["MH", "Mohale's Hoek Lesotho"], ["BB", "Butha-Buthe Lesotho"]]})
HERO_REGIONS.setdefault("MC", {"lang": "fr", "hl": "fr", "ceid": "MC:fr", "regions": [["MO", "Monte Carlo Monaco"], ["LC", "La Condamine Monaco"], ["MV", "Monaco-Ville"], ["FO", "Fontvieille Monaco"], ["LA", "Larvotto Monaco"], ["MC", "Monaco principality"]]})
HERO_REGIONS.setdefault("MH", {"lang": "mh", "hl": "en-MH", "ceid": "MH:en", "regions": [["MA", "Majuro Marshall Islands"], ["KW", "Kwajalein Marshall Islands"], ["AR", "Arno Atoll Marshall Islands"], ["JA", "Jaluit Marshall Islands"], ["WO", "Wotje Marshall Islands"], ["EB", "Ebon Marshall Islands"]]})
HERO_REGIONS.setdefault("NR", {"lang": "na", "hl": "en-NR", "ceid": "NR:en", "regions": [["YA", "Yaren Nauru"], ["AI", "Aiwo Nauru"], ["DE", "Denigomodu Nauru"], ["ME", "Meneng Nauru"], ["AN", "Anabar Nauru"], ["BU", "Buada Nauru"]]})
HERO_REGIONS.setdefault("PW", {"lang": "pau", "hl": "en-PW", "ceid": "PW:en", "regions": [["KO", "Koror Palau"], ["AI", "Airai Palau"], ["BA", "Babeldaob Palau"], ["PE", "Peleliu Palau"], ["AN", "Angaur Palau"], ["KA", "Kayangel Palau"]]})
HERO_REGIONS.setdefault("SC", {"lang": "crs", "hl": "en-SC", "ceid": "SC:en", "regions": [["VI", "Victoria Seychelles"], ["MA", "Mahe Seychelles"], ["PR", "Praslin Seychelles"], ["LD", "La Digue Seychelles"], ["II", "Seychelles islands"], ["OI", "Aldabra Seychelles"]]})
HERO_REGIONS.setdefault("SM", {"lang": "it", "hl": "it", "ceid": "SM:it", "regions": [["SM", "San Marino City"], ["BM", "Borgo Maggiore San Marino"], ["SE", "Serravalle San Marino"], ["DO", "Domagnano San Marino"], ["FI", "Fiorentino San Marino"], ["AC", "Acquaviva San Marino"]]})
HERO_REGIONS.setdefault("ST", {"lang": "pt", "hl": "pt-PT", "ceid": "ST:pt-150", "regions": [["AG", "Sao Tome city"], ["PR", "Santo Antonio Principe Sao Tome"], ["MZ", "Trindade Sao Tome"], ["LO", "Guadalupe Sao Tome"], ["CA", "Santana Sao Tome"], ["LE", "Neves Sao Tome"]]})
HERO_REGIONS.setdefault("SZ", {"lang": "ss", "hl": "en-SZ", "ceid": "SZ:en", "regions": [["HH", "Mbabane Eswatini"], ["MA", "Manzini Eswatini"], ["LU", "Siteki Eswatini"], ["SH", "Nhlangano Eswatini"], ["HH2", "Lobamba Eswatini"], ["MA2", "Matsapha Eswatini"]]})
HERO_REGIONS.setdefault("TV", {"lang": "tvl", "hl": "en-TV", "ceid": "TV:en", "regions": [["FU", "Funafuti Tuvalu"], ["NM", "Nanumea Tuvalu"], ["VA", "Vaitupu Tuvalu"], ["NU", "Nui Tuvalu"], ["NK", "Nukufetau Tuvalu"], ["NL", "Nukulaelae Tuvalu"]]})
HERO_REGIONS.setdefault("VC", {"lang": "en", "hl": "en-VC", "ceid": "VC:en", "regions": [["SG", "Kingstown Saint Vincent"], ["GR", "Bequia Grenadines"], ["SA", "Georgetown Saint Vincent"], ["CH", "Chateaubelair Saint Vincent"], ["SPA", "Barrouallie Saint Vincent"], ["SD", "Mesopotamia Saint Vincent"]]})
HERO_REGIONS.setdefault("VA", {"lang": "it", "hl": "it", "ceid": "VA:it", "regions": [["SP", "St Peter's Square Vatican"], ["SB", "St Peter's Basilica Vatican"], ["VM", "Vatican Museums"], ["VG", "Vatican Gardens"], ["AP", "Apostolic Palace Vatican"], ["VA", "Vatican City Pope"]]})
# 2026-12-30 clarity fix (owner: all countries clear + real hero images): collect EVERY image
# candidate on the publisher page (og/twitter meta, JSON-LD, srcset, lazy <img>), verify each
# one's real dimensions, keep the largest. Prefer >=1200px wide, accept >=800px; thin countries
# (AU/AE/LK/NP, few verified photos) fall back to >=600px so their hero still fills with real
# photos instead of placeholders. AU/AE/LK additionally get AMP-page + CDN-upscale fallbacks
# (paywalls/bot-walls/thumbnail CDNs are why those three were thin: AU 9/34, AE 15/33, LK 4/10).

# 2026-12-30 region disambiguation (owner: small-country hero foreign slides): generic district
# names ("North East", "Central", "Southern" in BW/NA...) searched bare match other countries.
# Qualify every non-IN region query with its country, quote generic names, and drop items whose
# headline names a foreign country without naming the home country/region.
_HERO_COUNTRY = {"AE":"United Arab Emirates","AR":"Argentina","AT":"Austria","AU":"Australia","BD":"Bangladesh",
 "BE":"Belgium","BG":"Bulgaria","BR":"Brazil","BW":"Botswana","CA":"Canada","CH":"Switzerland","CL":"Chile",
 "CN":"China","CO":"Colombia","CU":"Cuba","CZ":"Czechia","DE":"Deutschland","EG":"Egypt","ES":"España",
 "ET":"Ethiopia","FR":"France","GB":"United Kingdom","GH":"Ghana","GR":"Greece","HK":"Hong Kong","HU":"Hungary",
 "ID":"Indonesia","IE":"Ireland","IL":"Israel","IT":"Italia","JP":"Japan","KE":"Kenya","KR":"South Korea",
 "LB":"Lebanon","LT":"Lithuania","LV":"Latvia","MA":"Morocco","MX":"México","MY":"Malaysia","NA":"Namibia",
 "NG":"Nigeria","NL":"Nederland","NO":"Norway","NZ":"New Zealand","PE":"Peru","PH":"Philippines","PK":"Pakistan",
 "PL":"Polska","PT":"Portugal","RO":"Romania","RS":"Serbia","RU":"Russia","SA":"Saudi Arabia","SE":"Sweden",
 "SG":"Singapore","SI":"Slovenia","SK":"Slovakia","SN":"Senegal","TH":"Thailand","TR":"Türkiye","TW":"Taiwan",
 "TZ":"Tanzania","UA":"Ukraine","UG":"Uganda","US":"United States","VE":"Venezuela","VN":"Vietnam",
 "ZA":"South Africa","ZW":"Zimbabwe","NP":"Nepal","LK":"Sri Lanka","YE":"Yemen","SY":"Syria","IR":"Iran","MN":"Mongolia","LA":"Laos","BO":"Bolivia","GT":"Guatemala","PA":"Panama","CM":"Cameroon","MU":"Mauritius","GE":"Georgia","AM":"Armenia","AZ":"Azerbaijan","BY":"Belarus","MD":"Moldova","AL":"Albania","MK":"North Macedonia","BA":"Bosnia","ME":"Montenegro","MT":"Malta","LU":"Luxembourg","HN":"Honduras","NI":"Nicaragua","JM":"Jamaica","TT":"Trinidad and Tobago","BT":"Bhutan","MV":"Maldives","TJ":"Tajikistan","TM":"Turkmenistan","KG":"Kyrgyzstan","SO":"Somalia","LY":"Libya","SD":"Sudan","SS":"South Sudan","KP":"North Korea","HT":"Haiti","PS":"Palestine","BN":"Brunei","TL":"Timor-Leste","CD":"DR Congo","CG":"Republic of Congo","BF":"Burkina Faso","ML":"Mali","NE":"Niger","TD":"Chad","TG":"Togo","BJ":"Benin","GA":"Gabon","RW":"Rwanda","MW":"Malawi","MG":"Madagascar","MR":"Mauritania","LR":"Liberia","SL":"Sierra Leone","SV":"El Salvador","BZ":"Belize","BS":"Bahamas","GY":"Guyana","SR":"Suriname","SB":"Solomon Islands","VU":"Vanuatu","WS":"Samoa","TO":"Tonga","AD":"Andorra","AG":"Antigua and Barbuda","BB":"Barbados","BI":"Burundi","CF":"Central African Republic","CV":"Cabo Verde","DJ":"Djibouti","DM":"Dominica","ER":"Eritrea","FM":"Micronesia","GD":"Grenada","GM":"Gambia","GN":"Guinea","GQ":"Equatorial Guinea","GW":"Guinea-Bissau","KI":"Kiribati","KM":"Comoros","KN":"Saint Kitts and Nevis","LC":"Saint Lucia","LI":"Liechtenstein","LS":"Lesotho","MC":"Monaco","MH":"Marshall Islands","NR":"Nauru","PW":"Palau","SC":"Seychelles","SM":"San Marino","ST":"Sao Tome and Principe","SZ":"Eswatini","TV":"Tuvalu","VC":"Saint Vincent and the Grenadines","VA":"Vatican City"}
_HERO_GENERIC = {"north east","north-east","northeast","north west","northwest","south east","southeast",
 "south west","southwest","central","southern","northern","eastern","western","capital","coast",
 "highlands","midlands","north","south","east","west"}
_HERO_FOREIGN = ["nigeria","india","pakistan","england","scotland","wales","ireland","china","russia",
 "ukraine","israel","gaza","america","united states","australia","canada","france","germany","spain",
 "italy","brazil","mexico","japan","south korea","north korea","iran","iraq","afghanistan","bangladesh",
 "sri lanka","nepal","egypt","ethiopia","kenya","ghana","zimbabwe","zambia","mozambique","angola",
 "south africa","botswana","namibia","tanzania","uganda","turkey","saudi","qatar","dubai"]

def _hero_region_query(cc, name):
    """Country-qualified Google News query; India native-script states keep bare query."""
    if cc == "IN":
        return name + " when:24h"
    country = _HERO_COUNTRY.get(cc, cc)
    region = f'"{name}"' if name.strip().lower() in _HERO_GENERIC else name
    return f"{region} {country} when:24h"

def _hero_relevant(cc, name, title, source=""):
    """Drop foreign-country headlines pulled in by generic region names."""
    if cc == "IN":
        return True
    t = (title or "").lower()
    home = _HERO_COUNTRY.get(cc, "").lower()
    if home and home in t:
        return True
    if name.strip().lower() not in _HERO_GENERIC and name.lower() in t:
        return True
    return not any(f in t for f in _HERO_FOREIGN if f != home)

_HERO_BAD_IMG = None
_HERO_THIN = {"AU", "AE", "LK", "NP", "ID", "IE", "AT", "BE", "HK", "IL", "LB",
              "LV", "SI", "BW", "NA", "UG", "ZW", "EG", "LT", "RS", "SN", "TZ",
              "MA"}  # 600px fallback accepted (thin hero files, 2026-12-30)
_HERO_FALLBACK = _HERO_THIN - {"NP"}  # AMP + upscale + loose content-type fallbacks


def _hero_candidates(html, base, cc):
    """Ordered, deduped image candidate URLs from a publisher page (best hints first, capped)."""
    import html as _h, re as _re
    found = []  # (priority, hinted_width, url); lower priority = more likely the story photo

    def add(pri, url, hint=0):
        if not url:
            return
        url = urllib.parse.urljoin(base, _h.unescape(str(url).strip()))
        if (url.startswith("http") and not _HERO_BAD_IMG.search(url)
                and not _re.search(r"\.(svg|gif|ico)(\?|$)", url, _re.I)):
            found.append((pri, hint or 0, url))

    # meta og:image / twitter:image (attributes in any order) + <link rel="image_src">
    for tag in _re.findall(r"<(?:meta|link)\b[^>]*>", html, _re.I):
        attrs = {k.lower(): v for k, v in _re.findall(r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', tag)}
        key = (attrs.get("property") or attrs.get("name") or attrs.get("rel") or "").lower()
        if key in ("og:image", "og:image:url", "og:image:secure_url", "image_src"):
            add(0, attrs.get("content") or attrs.get("href"))
        elif key in ("twitter:image", "twitter:image:src"):
            add(2, attrs.get("content"))
    # JSON-LD image/thumbnailUrl (string, list, or {"url"|"contentUrl", "width"})
    for blob in _re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, _re.I | _re.S):
        try:
            stack = [json.loads(blob.strip())]
        except Exception:  # noqa: BLE001 - broken JSON-LD on the page, other candidates still count
            continue
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                for k, v in x.items():
                    if k in ("image", "thumbnailUrl"):
                        for u in (v if isinstance(v, list) else [v]):
                            if isinstance(u, dict):
                                hint = u.get("width")
                                add(1, u.get("url") or u.get("contentUrl"),
                                    int(hint) if str(hint or "").isdigit() else 0)
                            else:
                                add(1, u)
                    elif isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(x, list):
                stack += x
    # srcset: largest entry per <img>/<source>. Plain/lazy <img> src only for fallback
    # countries (elsewhere it is usually a related-story thumb and burns verification budget).
    for tag in _re.findall(r"<(?:img|source)\b[^>]*>", html, _re.I):
        attrs = {k.lower(): v for k, v in _re.findall(r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', tag)}
        ss = attrs.get("srcset") or attrs.get("data-srcset") or ""
        entries = [(u.rstrip(","), int(w)) for u, w in _re.findall(r"(\S+)\s+(\d+)w\b", ss)]
        if entries:
            url, hint = max(entries, key=lambda e: e[1])
            add(3, url, hint)
        elif ss.split():
            add(3, ss.split()[0].rstrip(","))
        elif cc in _HERO_FALLBACK:
            add(4, attrs.get("data-src") or attrs.get("data-lazy-src")
                or attrs.get("data-original") or attrs.get("src"))
    # AU/AE/LK: thumbnail CDN -> also ask the same CDN for a hero-size variant. The original
    # stays in the list and the variant is verified like any candidate, so a 403/404 on a
    # signed/unknown CDN costs one header read, never the photo.
    if cc in _HERO_FALLBACK:
        for pri, _hint, url in list(found):
            u = urllib.parse.urlsplit(url)
            q = [(k, "1600" if k.lower() in ("w", "width", "imgwidth", "maxwidth") else v)
                 for k, v in urllib.parse.parse_qsl(u.query)]
            path = _re.sub(r"/(\d{3,4})x(\d{3,4})/", "/1600x900/", u.path)
            path = _re.sub(r"([_-])(\d{3,4})x(\d{3,4})(\.\w+)$", r"\g<1>1600x900\g<4>", path)
            var = urllib.parse.urlunsplit((u.scheme, u.netloc, path, urllib.parse.urlencode(q), ""))
            if var != url:
                add(pri, var, 1600)
    found.sort(key=lambda t: (t[0], -t[1]))
    seen, out = set(), []
    for _pri, _hint, url in found:
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out[:10 if cc in _HERO_FALLBACK else 6]


async def _hero_verify(c, img, headers, cc):
    """(w, h) if img is a real, hero-shaped photo, else None. Header-only read (<=96KB):
    PIL reads dimensions from the header, so verifying several candidates stays cheap."""
    try:
        async with c.stream("GET", img, headers=headers, timeout=8) as ir:
            if ir.status_code != 200:
                return None
            ct = (ir.headers.get("content-type") or "").lower()
            if not ct.startswith("image/") and not (
                    cc in _HERO_FALLBACK and ct in ("", "application/octet-stream")):
                return None
            total = int(ir.headers.get("content-length") or 0)
            if 0 < total < 8_000:
                return None
            data = b""
            async for chunk in ir.aiter_bytes():
                data += chunk
                if len(data) >= 96_000:
                    break
        if len(data) < 8_000 and total < 8_000:
            return None  # tiny file = icon/placeholder, whatever its claimed dimensions
        from PIL import Image
        w, h = Image.open(io.BytesIO(data)).size
        if w < 600 or h < 300 or w / max(h, 1) > 3.2:
            return None
        return w, h
    except Exception:  # noqa: BLE001 - a dead candidate just loses to the next one
        return None


async def _hero_photo(c, a, sem):
    import re as _re
    global _HERO_BAD_IMG
    if _HERO_BAD_IMG is None:
        _HERO_BAD_IMG = _re.compile(r"(logo|placeholder|no[-_]?image|default|favicon|sprite|blank|1x1|pixel|/icons?/|icon[-_]|gstatic\.com|news\.google|og[-_]image\.png|avatar|gravatar|bbnb)", _re.I)
    UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
          "Accept-Language": "en-US,en;q=0.9", "Referer": "https://news.google.com/"}
    cc = a.get("country") or ""
    min_w = 600 if cc in _HERO_THIN else 800  # >=1200 preferred via largest-wins below
    # A reused verified photo is only replaced by a strictly larger one (unknown width = 800,
    # the old acceptance floor), so an upgrade attempt can never make a slide worse.
    keep_w = max(a.get("image_w") or 0, 800) if a.get("image_url") else 0
    link = a.get("link") or ""
    async with sem:
        try:
            pub = link
            if "news.google.com" in link:
                aid = link.split("/articles/")[1].split("?")[0]
                r = await c.get(f"https://news.google.com/rss/articles/{aid}", headers=UA, timeout=15)
                sg = _re.search(r'data-n-a-sg="([^"]+)"', r.text); ts = _re.search(r'data-n-a-ts="([^"]+)"', r.text)
                if not (sg and ts):
                    return
                req = ["Fbv4je", '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,'
                                  'null,null,0,1],"X","X",1,[1,1,1],1,1,null,0,0,null,0],'
                                  f'"{aid}",{ts.group(1)},"{sg.group(1)}"]']
                r2 = await c.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                                  data={"f.req": json.dumps([[req]])},
                                  headers={**UA, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}, timeout=15)
                u = json.loads(json.loads(r2.text.split("\n\n", 1)[1])[0][2])[1]
                if not (isinstance(u, str) and u.startswith("http") and "news.google.com" not in u):
                    return
                pub = u
            pages = [pub]
            if cc in _HERO_FALLBACK:
                # AU paywall/bot-wall (401/403) and AE/LK heavy pages often still serve a
                # clean AMP twin with the full-size photo; tried only if the real page
                # yields nothing acceptable.
                pages += [pub.split("?")[0].rstrip("/") + "/amp",
                          pub + ("&" if "?" in pub else "?") + "output=1"]
            best = None  # (w, h, img)
            for page in pages:
                try:
                    r = await c.get(page, headers=UA, timeout=15)
                except Exception:  # noqa: BLE001
                    continue
                if r.status_code != 200:
                    continue
                for img in _hero_candidates(r.text, str(r.url), cc):
                    got = await _hero_verify(c, img, UA, cc)
                    if got and (best is None or (got[0], got[0] * got[1]) > (best[0], best[0] * best[1])):
                        best = (got[0], got[1], img)
                    if best and best[0] >= 1920:
                        break  # already beyond hero size; verifying more only burns budget
                if best and best[0] >= min_w:
                    break
            if not best or best[0] < min_w or best[0] <= keep_w:
                return
            a["image_url"] = best[2]
            a["publisher_url"] = pub
            a["image_w"], a["image_h"] = best[0], best[1]
        except Exception:  # noqa: BLE001 - unverified slide is dropped/filtered later, never fatal
            return


# Phase-1 countries (owner 2026-12-30: selecting a country must show its states + real hero photos
# like India). These resolve FIRST and in parallel; previously countries were processed one-by-one
# alphabetically inside a 420s budget, so late-alphabet countries (US/RU/SA/SG/ZA) got 0 photos.
HERO_PHASE1 = "IN US GB CA AU DE FR JP CN RU BR ZA AE SA SG MY NZ KR IT ES NL PK BD NP LK".split()


async def _hero_resolve_photos(c, by_country):
    """by_country: {cc: [articles]} mutated in place. Phase-1 countries first, all in parallel
    (shared semaphore), then the rest with whatever budget remains. Previous snapshot's verified
    photos are reused by article_id. Candidates are picked round-robin by state so every state gets
    a verified photo before any state gets a second. Env: HERO_IMG_BUDGET_S (default 600),
    HERO_IMG_PER_COUNTRY (default 90 for Phase-1, 40 for others, IN = all)."""
    budget = float(os.environ.get("HERO_IMG_BUDGET_S", "600"))
    per_country = int(os.environ.get("HERO_IMG_PER_COUNTRY", "90"))
    deadline = time.time() + budget
    sem = asyncio.Semaphore(24)

    def round_robin(arts, cap):
        by_state = {}
        for a in arts:
            by_state.setdefault(a.get("state"), []).append(a)
        out, i = [], 0
        while len(out) < cap:
            added = False
            for lst in by_state.values():
                if i < len(lst) and len(out) < cap:
                    out.append(lst[i]); added = True
            if not added:
                break
            i += 1
        return out

    async def one_country(cc, cap):
        arts = by_country[cc]
        try:
            r = await c.get(f"https://raw.githubusercontent.com/paramjyothisribhagavan-crypto/bbnb-news-data/data/hero/{cc}.json", timeout=15)
            if r.status_code == 200:
                prev_arts = r.json().get("articles", [])
                prev = {x.get("article_id"): x for x in prev_arts if x.get("image_url")}
                # Truthful hero times (owner 2026-12-31): feeds sometimes move
                # a story's pubDate forward on update, so a story seen hours
                # ago reappeared as "54 min ago". Carry the earliest time we
                # have ever seen for the same story (id or headline) forward.
                import re as _re2
                def _nt(x):
                    return _re2.sub(r"[^0-9a-z\u0080-\uffff]+", "", (x.get("title") or "").lower())[:80]
                earliest = {}
                for x in prev_arts:
                    for k in (x.get("article_id"), _nt(x)):
                        if k and x.get("published_at") and (k not in earliest or x["published_at"] < earliest[k]):
                            earliest[k] = x["published_at"]
                for a in arts:
                    for k in (a.get("article_id"), _nt(a)):
                        if k in earliest and earliest[k] < (a.get("published_at") or "9999"):
                            a["published_at"] = earliest[k]
                    old = prev.get(a.get("article_id"))
                    if old:
                        a["image_url"] = old["image_url"]
                        for k in ("publisher_url", "image_w", "image_h"):
                            if old.get(k):
                                a[k] = old[k]
        except Exception:  # noqa: BLE001
            pass
        # two passes: first cap candidates; if too few verified, try the next batch too, plus
        # upgrade attempts for reused photos below the clarity bar (thin countries: <1200px,
        # others: <800px). Failures are not re-tried within a run; that budget goes to new
        # stories instead. An upgrade only replaces the old photo if strictly larger.
        attempted = set()
        for pass_no, pass_cap in enumerate((cap, cap * 2)):
            missing = [a for a in arts if not a.get("image_url") and id(a) not in attempted]
            upgrade = [a for a in arts if a.get("image_url") and a.get("image_w")
                       and a["image_w"] < (1200 if cc in _HERO_THIN else 800)
                       and id(a) not in attempted]
            todo = round_robin(missing if pass_no == 0 else missing + upgrade, pass_cap)
            attempted.update(id(a) for a in todo)
            if not todo or time.time() >= deadline:
                break
            try:
                await asyncio.wait_for(asyncio.gather(*(_hero_photo(c, a, sem) for a in todo)),
                                       timeout=max(1, deadline - time.time()))
            except asyncio.TimeoutError:
                pass
            if sum(1 for a in arts if a.get("image_url")) >= 32:
                break
        uses = {}
        for a in arts:
            if a.get("image_url"):
                uses[a["image_url"]] = uses.get(a["image_url"], 0) + 1
        for a in arts:
            if a.get("image_url") and uses[a["image_url"]] > 1:
                for k in ("image_url", "image_w", "image_h", "publisher_url"):
                    a.pop(k, None)
        verified = [a for a in arts if a.get("image_url")]
        states = {a.get("state") for a in verified}
        # Clearest slides first (stable: equal widths keep newest-first order; a reused photo
        # with unknown width counts as 800, the old acceptance floor).
        verified.sort(key=lambda a: -(a.get("image_w") or 800))
        # owner: every hero slide real + instant, no placeholder slides. Drop unverified
        # slides once >=8 verified remain (relaxed from >=12 + state coverage, which left
        # thin countries like LK 4/10 and AU 9/34 showing placeholders); below 8, verified
        # slides still lead so placeholders sit at the end of the rotation.
        if len(verified) >= 8:
            by_country[cc] = verified
        else:
            by_country[cc] = verified + [a for a in arts if not a.get("image_url")]
        clear = sum(1 for a in verified if (a.get("image_w") or 0) >= 1200)
        print(f"hero {cc}: {len(verified)}/{len(arts)} verified real photos "
              f"({clear} >=1200px), {len(states)} states")

    phase1 = [cc for cc in HERO_PHASE1 if cc in by_country]
    rest = [cc for cc in sorted(by_country) if cc not in HERO_PHASE1]
    await asyncio.gather(*(one_country(cc, len(by_country[cc]) if cc == "IN" else per_country)
                           for cc in phase1))
    if rest and time.time() < deadline:
        await asyncio.gather(*(one_country(cc, 80) for cc in rest))


async def hero_regions(c):
    import re, html as _h
    from email.utils import parsedate_to_datetime
    sem = asyncio.Semaphore(6)

    def clean(x):
        x = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", x or "", flags=re.S)
        return _h.unescape(re.sub(r"<[^>]+>", " ", _h.unescape(x))).strip()

    async def region(cc, ed, code, name, rl=None):
        # 2026-12-30: per-region language (India: each state in its own language)
        hl = (rl + "-IN" if rl == "en" else rl) if rl else ed['hl']
        ceid = f"{cc}:{rl}" if rl else ed['ceid']
        q = urllib.parse.quote(_hero_region_query(cc, name))  # country-qualified: generic regions must not pull foreign slides
        url = f"https://news.google.com/rss/search?q={q}&hl={urllib.parse.quote(hl)}&gl={cc}&ceid={urllib.parse.quote(ceid)}"
        async with sem:
            try:
                r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
                if r.status_code != 200:
                    return []
            except Exception:  # noqa: BLE001
                return []
        out = []
        for it in re.findall(r"<item>(.*?)</item>", r.text, flags=re.S)[:16]:
            g = lambda t: (re.search(rf"<{t}[^>]*>(.*?)</{t}>", it, flags=re.S) or [None, ""])[1]
            title, src = clean(g("title")), clean(g("source"))
            if not _hero_relevant(cc, name, title, src):
                continue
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
                        "hero_feed": code, "hero_lang": rl or ed["lang"]})
        return out

    os.makedirs(OUT + "/hero", exist_ok=True)
    # 2026-12-30: 69 countries -> fetch every country's regions at once (semaphore keeps Google at 8 parallel)
    all_lists = await asyncio.gather(*(asyncio.gather(*(region(cc, ed, *r) for r in ed["regions"]))
                                       for cc, ed in HERO_REGIONS.items()))
    by_country = {}
    for (cc, ed), lists in zip(HERO_REGIONS.items(), all_lists):
        seen, arts = {}, []
        per_region = 12 if len(lists) <= 15 else 6 if len(lists) <= 30 else 4  # few-region countries need more per region to fill ~40 hero slides
        cutoff = (datetime.now(timezone.utc).timestamp() - 24 * 3600)
        for l in lists:
            for a in l[:per_region]:
                # old stories rotate out: nothing older than 24h in the hero
                try:
                    if datetime.fromisoformat(a["published_at"]).timestamp() < cutoff:
                        continue
                except Exception:  # noqa: BLE001
                    continue
                k = a["title"].lower()[:70]
                if not k:
                    continue
                if k in seen:
                    # same headline via another region/outlet: one slide,
                    # earliest (truthful) published time
                    if a["published_at"] < seen[k]["published_at"]:
                        seen[k]["published_at"] = a["published_at"]
                    continue
                seen[k] = a; arts.append(a)
        arts.sort(key=lambda a: a["published_at"], reverse=True)
        by_country[cc] = arts
    await _hero_resolve_photos(c, by_country)
    for (cc, ed), lists in zip(HERO_REGIONS.items(), all_lists):
        arts = by_country[cc]
        with open(f"{OUT}/hero/{cc}.json", "w") as fh:
            json.dump({"country": cc, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "states": [{"code": a, "name": b} for a, b, *_ in ed["regions"]], "articles": arts}, fh,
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
