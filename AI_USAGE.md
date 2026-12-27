# AI Kullanım Raporu

## 1. Kullanılan araçlar ve işler

| Araç | Kullanıldığı iş |
|---|---|
| Claude Code (Opus) | Mimari, proje iskeleti (Django, Docker, CI), senaryo testleri, alan sözleşmesi, Rust normalizer, atomik yayın (`publish`), sync kuyruğu ve worker, web arayüzü, LLM ile kategori eşleme, büyük dosya ölçümleri, tek komutluk demo, bağımsız kod ve güvenlik incelemesi |
| Claude Code (Sonnet) | Gerçek veri profili, simüle banka, veritabanı şeması, kimlik doğrulama, banka istemcisi, profiling, okuma API'si |
| Codex (GPT) | Plan taslakları ve eleştirileri; ikinci model olarak bağımsız inceleme (sözleşme vektörleri, Rust normalizer, profiling, `publish`) |

**Çalışma düzeni.** Önce altı bağımsız plan taslağı üretildi (3 Claude, 3 Codex), taslaklar birbirine eleştirtildi ve tek bir plan çıkarıldı. Kod ve testler küçük iş paketleri hâlinde AI araçlarıyla geliştirildi. Her paket ayrı bir dalda ilerledi ve kodu yazandan farklı bir ajan tarafından incelendi. Kural: CI yeşil olmadan ve engelleyici inceleme bulguları giderilmeden birleştirme yok. Birkaç son düzeltme ikinci kez incelenmedi; çoğu testle doğrulandı.

## 2. En önemli promptlar

1. **Önce test: görevdeki dört senaryo.** "Docstring görev cümlesini birebir içersin… Testler gerçek banka → worker `--once` → API zincirini kullanır."
   Böylece başarı ölçütü koddan önce, görev metninden çıkarıldı.
2. **Gerçek veri profili.** "Plandaki her doğrulanmış sayıyı ölçtüğün değerle karşılaştır. Uyuşmazlık varsa tanımını tekrar kontrol et ve nedenini açıkla."
   Plandaki iki sayı bu sayede düzeltildi. Testler veriyle ilgili sayıları `tests/fixtures/expected_real.json` dosyasından okur.
3. **Alan sözleşmesi.** "Gerçek veride sayısı > 0 olan hiçbir kural ERROR olamaz."
   Bu cümle kalıcı bir teste çevrildi; bir kural yanlışlıkla ERROR yapılırsa test kırılıyor.
4. **Atomik yayın.** "one step per numbered block …" ve "Severity from fields.toml … never hardcode."
   Transaction adımları kodda da numara sırasıyla okunabiliyor.
5. **Bağımsız inceleme.** "Bu kodu sen yazmadın. Salt okunur çalış. Gerçek kusur ara: temiz klonda, CI'da, yarış koşulunda, güvenlikte. Engelleyici sorunu nit'ten ayır."
   Log maskesi, yarım dosya ve NUL karakteri hataları bu tür incelemelerde yakalandı.

## 3. AI'ın yanlış, eksik veya riskli önerileri

| Öneri | Neden sorunluydu | Nasıl fark edildi | Düzeltme |
|---|---|---|---|
| `ödenen + kalan = toplam taksit` kuralı ERROR olsun | Gerçek veride 18.851 kredi buna uymuyor; verilen örnek dosyalar reddedilirdi | Kural gerçek CSV üzerinde sayıldı | WARNING yapıldı; gerçek verinin 0 ERROR ile yüklenmesi test ediliyor |
| Null oranı için `1 - COUNT(col)/COUNT(*)` | PostgreSQL tamsayı bölmesi yapar, sonuç yalnız 0 ya da 1 olur | Çapraz plan incelemesi | Sayısal bölme ve özel test |
| Oranın birimini değerin büyüklüğünden tahmin etmek | %0,9 değeri %90'a dönüşebilirdi | Çapraz plan incelemesi | Birim, sütun sözleşmesinde sabit |
| Rust: uyarı veren değeri NULL yapmak | Uyarı veriyi değiştirmemeli | Codex, derlenmiş programa bozuk girdiler verdi | Değer korunuyor; regresyon testi eklendi |
| Log maskesi yalnız mesajı temizliyordu | API anahtarı hata izinde (traceback) düz metin görünüyordu | Güvenlik incelemesi | Hata izi de maskeleniyor |
| İndirmede yalnız bazı hatalarda geçici dosyayı silmek | Kesinti veya dolu disk yarım dosya bırakıyordu | Bağımsız inceleme | Her durumda temizlik (`try/finally`) |
| Ret raporu yazılırken işin bankası denetlenmiyordu | Yanlış parametreyle bir bankanın hata örnekleri diğerine yazılabilirdi | Codex incelemesi | `publish` ile ortak kontrol |
| Hatalı hücre değerini olduğu gibi JSONB'ye yazmak | NUL karakteri raporun kaydını engelliyordu | İki inceleme de ayrı ayrı buldu | Karakter görünür biçimde yazılıyor |
| Worker'ın kuyruk boşalana kadar yeni sürümlere bakmaması | Sürekli sync isteyen bir banka, diğerlerinin güncellenmesini durdurabilirdi | Bağımsız inceleme, gerçek worker'a sürekli istek gönderdi | Bankalar düzenli aralıkla soruluyor, iki soru arasında bir iş çalışıyor |
| Cevap vermeyen bankayı her listede tekrar tekrar denemek | Tek bir sessiz banka, diğerlerini dakikalarca bekletiyordu | Bağımsız inceleme, sanal saatle ölçtü | Taramada tek istek ve 5 saniye sınırı |
| Sync bitince yükleme sayfasını yeniden yüklemek | Başarısız olmuş bir yüklemeyi kullanıcı düğmeye basmadan tekrar gönderiyordu | Bağımsız inceleme, tarayıcıda denedi | Sayfa yenilemesi yalnız GET ile yapılıyor |
| Yükleme korumasında `/api/` adreslerini atlamak | Giriş yapmamış biri büyük dosyaları diske yazdırabiliyordu | Bağımsız inceleme, 800 MB'lık istek gönderdi | Dosyalar okunmadan `415` ile reddediliyor |
| Kirli veri testinin yazımları sözleşmenin kendisinden alması | Sözleşmede bir eşleme yanlış olsa test yine geçerdi | Bağımsız inceleme `UNPAID` eşlemesini bozdu, hiçbir test kırılmadı | Kabul edilen her yazım, elle yazılmış test vektörlerine eklendi |
| Mükerrer kredide bütün çapraz kontrolleri çalıştırmak | Eşleşme sayısı patlayıp zaman aşımına yol açabilirdi | Codex incelemesi | Mükerrer bulununca bu kontroller atlanıyor |

İnceleme çıktısı da sorgulandı: Codex'in bir test satırı hakkındaki uyarısı, dosyanın baytlarına bakılınca yanlış alarm çıktı ve uygulanmadı.

## 4. AI çıktısının doğrulanması

- **Birim testleri:** Normalizasyon, alan sözleşmesi, kimlik doğrulama, tenant izolasyonu, banka istemcisi, SQL kontrolleri, profiling ve API için ayrı testler var. Python tarafı pytest, Rust tarafı `cargo test` ile çalışır.
- **Gerçek PostgreSQL:** Transaction, kilit ve COPY davranışı taklit edilmez, PostgreSQL 16 üzerinde test edilir.
- **Gerçek veri regresyonu:** Verilen dört CSV'de kural sayıları, bağımsız profil betiğinin sonuçlarıyla karşılaştırılır. Veri depoda olmadığı için bu testler CI'da değil, yerelde çalışır.
- **Hata enjeksiyonu ve eşzamanlılık:** Yayın yarıda kesilir, eski bir sürümün yenisini ezemediği sınanır, yayın sırasında ikinci bir bağlantıdan okuma yapılır.
- **Mutasyon kontrolü:** Kritik korumalar geçici olarak bozulur ve ilgili testin kırmızıya döndüğü görülür. Dönmüyorsa test güçlendirilir.
- **Çalışan sistemde kontrol:** `make scenarios`, dört görev senaryosunu Docker'daki sisteme karşı HTTP üzerinden dener.
- **Bağımsız inceleme:** Kod, onu yazmayan bir ajan tarafından, kritik parçalarda ikinci bir modelle de incelenir.
- **CI:** Her PR'da ruff, pytest, rustfmt, clippy ve `cargo test` çalışır.

## 5. Kendi değerlendirmem

Bu projede çalışma düzenini ve aşağıdaki kararları ben belirledim.

- **Çalışma düzeni:** Claude ve Codex'i birlikte kullandım. Her iş ayrı dalda ve PR'da ilerlesin, yazılanı başka bir ajan ya da model denetlesin, CI yeşil olmadan birleştirme olmasın istedim.
- **LLM bölümü:** Ek puanlık bu bölümün de yapılmasını istedim. Dış bir API anahtarı yerine yerelde çalışan Qwen3 modelini seçtim; böylece kategori değeri bilgisayardan çıkmıyor.
- **Birimi belirsiz oranlar:** Yüzde sütununda `0.9` gibi birimsiz bir değer gelince dosyanın reddedilmemesine karar verdim. Değer yüzde olarak okunuyor (%0,9) ve `N013` uyarısı veriliyor. Banka aslında %90 demek istediyse sonuç yanlış olur, uyarı bu yüzden önemli.
- **Çıkardığım ders:** 3. bölümdeki önerilerin çoğu ilk bakışta makul duruyor. Hatalar, kurallar gerçek veride sayılınca veya kod başka bir ajan tarafından incelenip denenince ortaya çıktı. Bu yüzden AI çıktısını denetlenmeden doğru saymamak gerekiyor.
