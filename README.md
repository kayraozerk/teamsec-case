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

Arayüzde CSV çifti yüklenir, sync başlatılır; krediler, taksitler, alan profili, doğrulama sonuçları ve iş geçmişi görülür.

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
```

`/api/data` kredilerde numaranın bir parçasıyla aramayı da destekler: `&search=0012`. API yalnız JSON kabul eder; dosya gönderilirse `415` döner. Para ve oranlar kesinlik kaybolmasın diye metin olarak döner.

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

Banka, Rust normalizer, atomik yayın, otomatik sync, REST API ve web arayüzü hazır. Dört görev senaryosu banka, worker, Rust, PostgreSQL ve API zincirinin tamamı üzerinde çalışır; `make scenarios` aynı kontrolleri Docker'da çalışan sisteme karşı yapar. 200 MiB'lık dosyaların [ölçümleri](docs/performance.md) ve [bilinen sınırlar](Architecture.md#10-bilinen-sınırlar) belgelerdedir. Opsiyonel LLM destekli normalizasyon yapılmadı; tanınmayan kategori `UNKNOWN` olarak işaretlenir ve sürüm reddedilir.
