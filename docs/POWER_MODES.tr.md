# Güç modları: sakin mod ve odak modu

[English](POWER_MODES.md)

Telegram'dan Jarvis'e kendi cümlelerinle yaz: sen yokken bilgisayar sakin kalsın ya da gücünü o an çalıştığın işe versin.

| Örneğin şunu yazarsın | Jarvis ne yapar? |
|---|---|
| "Ben çıkıyorum, bilgisayar boşuna yorulmasın" | **Sakin mod (nöbet):** listedeki programları kapatır, tasarruflu güç planına geçer, ekranı kapatır. PC açık ve ulaşılabilir kalır. |
| "Şu an çalıştığım işlere odaklan" | **Odak modu:** çalıştığın programların **hepsini** açık bırakır, diğer bütün uygulamaları kapatır, seninkilere öncelik verir, yüksek performans planına geçer. Neyi neden açık bıraktığını yazar. |
| "Sadece Chrome kalsın, Claude dahil her şeyi kapat" | Yalnızca söylediğini bırakır. |
| "Discord'u kapat, kullandıklarım dursun" | Senin sözün, Jarvis'in gözleminden önce gelir. |
| "Geldim" / "her şeyi eski haline getir" | Eski güç planına döner, kapattıklarını yeniden açar. |
| "Docker'ı da kapat" | Yalnızca o programdan kapanmasını ister. |
| "Hangi moddayız?" | Modu ve çalışan programları söyler. |

Ezberlenecek komut yok, bunlar yalnızca örnek. Cümleni Claude yorumlar; ne istediğin belli değilse Jarvis sorar.

## Söylediklerini unutmaz

| Örneğin şunu yazarsın | Jarvis ne yapar? |
|---|---|
| "Discord'u bir daha kapatma" / "onu kapatmamalıydın" | Artık hiçbir modda kapatmaz. Az önce kapattıysa yeniden açar. |
| "Epic'i her seferinde kapat" | Yakın zamanda kullanmış olsan da iki modda da kapatır; önünde açıksa ya da görüşmedeyse kapatmaz. |
| "Discord için söylediğimi unut" | Yine kullanımına göre karar verir. |
| "Bunu site işi diye kaydet" | O an kullandığın programları bir düzen olarak saklar. |
| "Site işine geçiyorum" | O düzenin eksik programlarını açar ve onlara odaklanır. Çalışan ya da görüşmede olan programlar açık kalır. |
| "Site işi düzenini sil" | Onu unutur. |

Önce o an söylediğin, sonra kuralların, en son Jarvis'in gözlemi geçerlidir.

## Önerir, ama yalnızca önerir

- RAM 3 dakika boyunca en az %85 doluysa, bir saattir kullanmadığın programları yazıp kapatayım mı diye sorabilir. En
  fazla 6 saatte bir ve yalnızca sen PC başındayken.
- Odak modunun kapattığı bir programı iki kez yeniden açarsan, hep açık kalsın mı diye sorar.

Kendi cümlenle cevap verirsin. Sen evet demeden hiçbir şey kapanmaz. "Böyle öneriler yapma" dersen ilkini bırakır.

Program kapattıktan sonra ne kadar RAM boşaldığını da yazar.

## Neyle çalıştığını nereden biliyor?

Jarvis çalıştığı sürece sessizce izler. Şunlardan en az biri doğruysa o program kullanılıyor sayılır:

| Neden | Nasıl anlaşılır? |
|---|---|
| önünde açık | en öndeki pencere odur |
| az önce kullanıyordun | etkin olduğun son 30 dakikada en az 1 dakika önde durmuştur |
| arka planda çalışıyor | kendisi ya da başlattığı bir program işlemciyi kullanıyor veya veri taşıyordur; ya da bir Claude Code oturumu meşguldür |
| görüşme var | mikrofonu veya kamerayı kullanıyordur |
| ses çalıyor | yakın zamanda en az 20 saniye ses çıkarmıştır (yalnızca odak modunda; bildirim sesi sayılmaz) |

Böylece başka pencerelerin altında kalsa bile çalışması gereken program açık kalır. Sakin mod da çalışan ve görüşmede olan
programlara dokunmaz; o zaman iş yavaşlamasın diye güç planını da düşürmez. Jarvis'in yaklaşık 5 dakika izlemesi gerekir;
daha erken sorarsan hangi programlarla çalıştığını sana sorar.

**Gizlilik:** Yalnızca program adları ve saniyeler, iki saat boyunca, senin bilgisayarındaki Jarvis veritabanında tutulur.
Seni anlayabilmesi için program adları mesajınla birlikte Claude'a gider. Pencere başlıkları, sayfalar, dosyalar ve
bastığın tuşlar hiç okunmaz, ses de kaydedilmez: Jarvis yalnızca bir programın ses çıkardığını görür. Kuralların ve
düzenlerin sen silene kadar kalır.

## Gerekenler

- Windows 10 veya 11 ve Telegram'ı kurulmuş, çalışan bir Jarvis (`python jarvis.py serve`): [README](../README.md).
- Başka bir şey kurmak gerekmez. Yönetici izni istemez.

## Programları seçmek

Odak modu neyi kullandığına bakarak karar verir, seçilecek bir şey yok. Sakin mod için `config/power.json` dosyasını düzenle, sonra Jarvis'i yeniden başlat:

```json
{"name": "Discord", "exe": ["discord.exe"], "policy": "close", "tray": true}
```

- `exe`: programın Görev Yöneticisi'ndeki dosya adları, küçük harfle; yeniden açarken ilki kullanılır.
- `policy`: `close` = sakin mod kapatır ve sonra geri açar; `focus` = sakin modda açık kalır, yalnızca odak modu kapatır.
- `tray`: çarpıya basınca saatin yanına inen programlar için.
- `tray_args`: böyle bir programı saatin yanında başlatan seçenekler; önceden penceresi yoksa kullanılır.
- `reopen_args`: yeniden açarken verilecek ek seçenekler (isteğe bağlı), ör. Chrome için `--restore-last-session`.

## Yapmadıkları

- **Hiçbir programı zorla kapatmaz.** Kaydedilmemiş iş soran program açık kalır ve sana söylenir. İsteğe uymayan tepsi
  programı arka planda kalır.
- Ayar dosyasında ne yazarsa yazsın Jarvis'in kendisini, Windows'un parçalarını ve terminal pencerelerini (içinde çalışan
  iş sorulmadan yarım kalır) **kapatmaz.** Odak modu Telegram'ı da açık bırakır: Jarvis'le oradan konuşuyorsun.
- PC'yi uyutmaz, kapatmaz, yeniden başlatmaz. Uyumasını engelleyemezse güç planına dokunmaz.
- Mesajın 10 dakikadan geç okunabildiyse hiçbir şeyi kapatmaz, yeniden sorar.

## Sınırları

- Tarayıcı bütün olarak açık kalır ya da kapanır, tek tek sekme seçemez.
- Yalnızca bekleyen bir program (mesaj beklediğin sohbet) kullanılmıyor görünebilir. Adını söyle ya da kural yap.
- Düzen programları açar, içlerinde açık olan belge ve sayfaları değil.
- Odak modu Claude uygulamasını kapalı tutarken ona telefondan bağlanamazsın, içinde süren iş de durur. Jarvis Claude
  Code'u ayrıca kullandığı için seni anlamaya devam eder.
- Cümleni anlamak için Claude gerekir. Kullanım limiti dolduğunda ya da internet yokken mesajın bekler; "geldim" de.
- Gizli sekmeler ve yarım kalan formlar geri gelmez.
- Program kapatmak en çok belleği boşaltır. Elektrik kazancı bilgisayara göre değişir; prizden ölçmek gerekir.

Kod: [pcmodes](https://github.com/tatibabuz/pc-power-modes) paketi; `core/pc.py` onu bağlar, `core/chat.py` (`power_mode`)
cümleyi anlar. Testler: `python -m unittest tests.test_pc`; modların kendi testleri pcmodes'tadır.
