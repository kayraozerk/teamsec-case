# TeamSec Financial Data Integration Adapter

Simüle bir bankadan RETAIL ve COMMERCIAL kredi portföylerini çeken, Rust ile normalize edip doğrulayan ve PostgreSQL veri ambarında her `(tenant_id, loan_type)` için atomik olarak değiştiren çok kiracılı adaptör.

[Mimari](Architecture.md) · [AI kullanım raporu](AI_USAGE.md)

## Klasör yapısı

```
├── external_bank/      # Simüle banka API'si
├── adapter/            # Ana kod: istemci, Rust normalizer, doğrulama, ambar, profiling
├── api/                # REST API
├── dashboard/          # Web arayüzü
├── tests/              # Testler
├── scripts/            # Demo, senaryolar, büyük dosya üretici ve ölçüm
├── docs/               # Büyük dosya ölçümleri
├── README.md
├── Architecture.md
└── AI_USAGE.md
```

## Kurulum

Gerekenler: Docker, `make` ve `python3`. Yerel test için ayrıca [uv](https://docs.astral.sh/uv/), Rust ve PostgreSQL 16.

```bash
make demo         # sistemi kurar; üç bankaya kullanıcı, API anahtarı ve örnek veri ekler
make scenarios    # dört görev senaryosunu çalışan sistemde dener, PASS/FAIL yazar
```

`make demo` adresi, kullanıcıları ve denenecek adımları yazar. Parola ve anahtarlar `.local/demo-credentials.json` dosyasında da durur. Komut tekrar çalıştırılabilir, var olan veriye dokunmaz. Örnek veri uydurmadır.

Web arayüzü ve API `http://localhost:8000`, banka `http://localhost:8001` adresindedir. Bu portlar doluysa önce `make env` çalıştırıp `.env` içindeki `WEB_PORT`, `BANK_PORT` ve `DB_HOST_PORT` (5433) değerlerini değiştirin.

Arayüzde CSV çifti yüklenir, sync başlatılır; krediler, taksitler, alan profili, doğrulama sonuçları, iş geçmişi ve AI eşlemeleri görülür.

Örnek veri olmadan başlatmak ve kullanıcı eklemek için:

```bash
make up
docker compose exec web python manage.py create_dashboard_user --tenant BANK001 --username ayse
docker compose exec web python manage.py create_api_key --tenant BANK001 --name demo
```

Verilen maskeli CSV'ler depoda yoktur. Klasörünü `make data-link DATA_SRC=/csv/klasoru` ile belirtin; ardından `make demo DATA=masked` onları üç bankaya bölerek yükler ve demo verisinin yerine geçirir.

## Multi-tenant tasarım kararı

**Yöntem:** Paylaşılan şema; her veri tablosunda `tenant_id`, veri ambarında bileşik anahtarlar.

**Neden:** Üç tenant aynı veri yapısını kullanıyor. Tek şemada tek migration yeterli, işletim basit. İzolasyon tek bir filtreye bırakılmıyor:

- Tenant istekten değil, API anahtarından veya oturumdan alınır.
- Tenant tablolarına filtresiz ORM sorgusu hata fırlatır.
- Veri ambarında birincil ve yabancı anahtarlar `tenant_id` içerir.

| Alternatif | Neden seçilmedi |
|---|---|
| Tenant başına şema | Her migration tenant sayısı kadar tekrarlanır |
| Tenant başına veritabanı | En güçlü ayrım, ama üç tenant için işletim yükü fazla |

## API

### Simüle banka

`BANK_KEY`, `.env` içindeki `BANK_KEYS` listesinde o tenant'a ait anahtardır.

```bash
BANK_KEY=...

# CSV çiftini yükle ve yayımla
curl -H "X-Bank-Key: $BANK_KEY" -F credit=@credit.csv -F payment=@payment.csv \
  "http://localhost:8001/bank/BANK001/RETAIL/uploads?publish=true"

# Güncel veriyi değiştir: publish=true olmadan yüklenen dosyanın upload_id değeriyle
curl -X PUT -H "X-Bank-Key: $BANK_KEY" -H "Content-Type: application/json" \
  -d '{"upload_id": "..."}' http://localhost:8001/bank/BANK001/RETAIL/current

# Güncel veriyi oku
curl -H "X-Bank-Key: $BANK_KEY" "http://localhost:8001/bank/BANK001/RETAIL/current?file=credit&limit=100"
```

### Adaptör

`/api/health` dışındaki uçlar kimlik ister: `X-API-Key` başlığı veya oturum. Kimlik yoksa `401`, başka tenant istenirse `403`, geçersiz parametrede `400` döner.

```bash
KEY=...      # create_api_key çıktısı

# Sync başlat, ardından cevaptaki status_url ile durumunu sor
curl -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"tenant_id": "BANK001", "loan_type": "RETAIL"}' http://localhost:8000/api/sync

# Krediler
curl -H "X-API-Key: $KEY" "http://localhost:8000/api/data?tenant_id=BANK001&loan_type=RETAIL&page=1&page_size=50"

# Taksitler
curl -H "X-API-Key: $KEY" "http://localhost:8000/api/data?tenant_id=BANK001&loan_type=RETAIL&resource=installments&loan_account_number=LOAN_000012"

# Alan istatistikleri
curl -H "X-API-Key: $KEY" "http://localhost:8000/api/profiling?tenant_id=BANK001&loan_type=RETAIL"

# İş geçmişi ve doğrulama sonuçları
curl -H "X-API-Key: $KEY" "http://localhost:8000/api/jobs?loan_type=RETAIL"
curl -H "X-API-Key: $KEY" "http://localhost:8000/api/validation?loan_type=RETAIL"

# LLM'in eşlediği kategori değerleri
curl -H "X-API-Key: $KEY" "http://localhost:8000/api/llm-mappings"
```

`/api/data` kredilerde numaranın bir parçasıyla aramayı da destekler: `&search=0012`. API yalnız JSON kabul eder; dosya gönderilirse `415` döner. Para ve oranlar kesinlik kaybolmasın diye metin olarak döner.

## LLM destekli kategori eşleme (opsiyonel)

Sözlükte olmayan bir kategori değeri (ör. `KPL`) normalde `UNKNOWN` olarak işaretlenir ve sürüm reddedilir. Bu özellik açıksa worker, değerin hangi standart koda karşılık geldiğini bir dil modeline sorar. Varsayılan model bilgisayarda çalışır; API anahtarı gerekmez.

```bash
make llm          # Qwen3 4B modelini başlatır (Apple işlemcili Mac; ilk seferde 2 GB iner), açık kalmalı
# .env içinde LLM_ENABLED=true yapın, ardından:
make up
```

OpenAI chat API'sini konuşan başka bir sunucu (Ollama, LM Studio veya bir bulut servisi) için `.env` içindeki `LLM_DOCKER_URL` (Docker içinden görünen adres), `LLM_BASE_URL` (aynı sunucunun bilgisayardan görünen adresi, `make llm-check` için), `LLM_MODEL` ve gerekiyorsa `LLM_API_KEY` değiştirilir. Ortamdaki proxy ayarları kullanılmaz. Yalnız yukarıdaki kurulum denendi.

**Modele ne gidiyor?** Bankadan gelen veri olarak yalnız eşlenecek kategori değeri gider. Yanında sütun adı ve kendi sözlüğümüz (kodlar, anlamları ve bilinen yazımlar) bulunur. Kredi, müşteri ve banka bilgisi gönderilmez, çünkü eşleme için gerekmez. Yerel modelle bu değer de bilgisayardan çıkmaz. Adres bir dış servisi gösterebileceği için aşağıdaki kurallar her durumda geçerlidir. Şunlar hiç gönderilmez:

- 40 karakterden veya dört kelimeden uzun metinler ve art arda dört rakam içeren değerler (kimlik, tarih),
- 20'den fazla yeni bilinmeyen değeri olan sütunlar,
- Rust denetiminde başka bir kuraldan da hata almış sürümlerin değerleri.

Bu denetim yazıma bakar, anlama bakamaz: sütunlar kaymışsa ve dosyada en çok 20 farklı ad varsa, `AYŞE YILMAZ` gibi bir değer kategori sanılıp gönderilebilir.

- **Doğrulama:** Cevap, o sütunun kod listesiyle bizim tarafta karşılaştırılır. Listede olmayan veya belirsiz cevap kabul edilmez.
- **Fallback:** Servise ulaşılamazsa ya da cevap geçersizse değer `UNKNOWN` kalır ve `N009` hatasıyla raporlanır. Elle yeni bir sync tekrar sorar.
- **Prompt injection:** Değer, talimatlardan ayrı bir JSON alanında ve tek başına gönderilir; modelin aracı yoktur. Kötü niyetli bir değer en fazla kendisi için listedeki yanlış bir kodu seçtirebilir.
- **Cache ve kayıt:** Cevap banka başına bir kez alınır, `ctl_llm_mapping` tablosunda değer, kod, model ve zamanla saklanır, arayüzde **AI eşlemeleri** sekmesinde görünür. Eşlenen satırlar ayrıca `N014` uyarısıyla sayılır, çünkü model listedeki yanlış kodu da seçebilir.
- **Doğruluk:** `make llm-check`, elle etiketlenmiş 47 değeri gerçek modele sorar. Qwen3 4B 44 tanesini doğru eşledi, birine belirsiz dedi, ikisinde yanlış kod seçti (`ÖDNMŞ` → `OPEN`, `7A` → `ACTIVE`). İstem bu değerlerin çoğuna bakılarak seçildi; yeni değerlerde sonuç daha düşük olabilir.
- **Testler:** LLM her testte sahtedir; ağ kapalıdır.

## Testler

```bash
make test-fast    # pytest + cargo test
make test         # ek olarak gerçek veri regresyonu
make test-slow    # 200 MiB'lık dosyayı iki kez yükler (4-6 dakika)
make bench        # süre, bellek ve disk ölçümü
make lint         # ruff, clippy, rustfmt
```

Testler yerelde çalışan PostgreSQL 16'yı kullanır; bağlantı ayarları `.env` dosyasındadır. Rolün veritabanı ve rol oluşturma yetkisi olmalıdır; parolası `.env` içindeki `POSTGRES_PASSWORD` değeridir:

```bash
createuser -P -d -r app_owner && createdb -O app_owner teamsec
```

| Görev senaryosu | Test |
|---|---|
| BANK001 verisi çekilirken BANK002 verisi gelmez | `test_scenario_1_tenant_isolation` |
| RETAIL ve COMMERCIAL ayrı çekilir | `test_scenario_2_retail_commercial_separate` |
| 1000 kredi, sonra 2000 kredi → 2000 | `test_scenario_3_replace_not_append` |
| Geçersiz veri gelince eski veri korunur | `test_scenario_4_invalid_keeps_old` |

## Durum

Banka, Rust normalizer, atomik yayın, otomatik sync, REST API ve web arayüzü hazır. Dört görev senaryosu banka, worker, Rust, PostgreSQL ve API zincirinin tamamı üzerinde çalışır; `make scenarios` aynı kontrolleri Docker'da çalışan sisteme karşı yapar. 200 MiB'lık dosyaların [ölçümleri](docs/performance.md) ve [bilinen sınırlar](Architecture.md#10-bilinen-sınırlar) belgelerdedir. Opsiyonel LLM destekli normalizasyon da yapıldı, varsayılan olarak kapalıdır.
