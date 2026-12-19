# Flota VLM — pozycje statków Van Laar Maritime

Aplikacja w telefonie: mapa i tabela 32 statków floty, podział na **w morzu / w porcie / na kotwicy**.
Dane pochodzą z Wingo Marine API. Bez klucza API aplikacja działa w trybie DEMO z przykładowymi pozycjami.

## Pliki

| Plik | Co to jest |
|---|---|
| `app.py` | aplikacja (Streamlit) |
| `ships.csv` | lista statków: nazwa, typ, IMO, MMSI, znak wywoławczy (IMO z kart technicznych armatora) |
| `ports.csv` | strefy portów (środek + promień w Mm). Współrzędne są przybliżone, popraw je według potrzeb |
| `requirements.txt` | biblioteki dla hostingu |
| `secrets_przyklad.toml` | wzór sekretów do wklejenia w Streamlit Cloud (nie wgrywaj z prawdziwym kluczem) |

## Uruchomienie (jednorazowo, ok. 15 min, najwygodniej z Chromebooka)

1. **Klucz Wingo**: załóż konto na https://wingo-marine.com (darmowe 200 kredytów, bez karty) i wygeneruj klucz API.
2. **GitHub**: utwórz nowe **prywatne** repozytorium, kliknij *Add file → Upload files* i przeciągnij wszystkie pliki z tego folderu. Zatwierdź przyciskiem *Commit changes*.
3. **Streamlit Cloud**: wejdź na https://share.streamlit.io i zaloguj się kontem GitHub. Kliknij *Create app*, wybierz repozytorium i plik `app.py`, potem *Advanced settings → Secrets*. Wklej zawartość `secrets_przyklad.toml` z uzupełnionym kluczem i hasłem, a na końcu kliknij *Deploy*.
4. **Telefon**: otwórz adres aplikacji (…streamlit.app), w menu przeglądarki wybierz *Dodaj do ekranu głównego*.

## Kredyty: ile to kosztuje

- **Bez floty** (konto darmowe) każde odświeżenie odpytuje statki pojedynczo: **32 kredyty**. 200 darmowych kredytów wystarczy na około 6 odświeżeń, czyli na sprawdzenie, czy Wingo widzi Twoje statki.
- **Z flotą** (plan Starter, €9,99/mies., 10 000 kredytów):
  1. Załóż flotę w panelu Wingo i wpisz jej numer jako `WINGO_FLEET_ID` w sekretach.
  2. Ustaw `REFRESH_MINUTES = 10`.
  3. W aplikacji otwórz *Ustawienia i informacje* i kliknij *Dodaj wszystkie statki do floty*.

  Od tej chwili odświeżenie całej floty kosztuje **2 kredyty**. Nawet przy odświeżaniu co 10 minut przez całą dobę daje to ok. 8 640 kredytów miesięcznie.
- Dane pobierają się tylko wtedy, gdy ktoś otworzy aplikację, i nie częściej niż co `REFRESH_MINUTES`. Wielokrotne otwieranie nie zużywa dodatkowych kredytów.

## Funkcje

- **Mapa**: statki, znaki nawigacyjne (OpenSeaMap), farmy wiatrowe (EMODnet) i Twoje pliki GPX z folderu `mapy/`. Warstwy włącza się ikoną w rogu mapy.
- **Tabela**: sortowanie po kolumnach, ⚠ przy statkach bez sygnału, przycisk *Pobierz tabelę (Excel)*.
- **Statek**: karta statku (bandera, znak, IMO, rok, długość, GT, link do karty PDF armatora) oraz pogoda na pozycji: wiatr w kn i °B, porywy, fala i prognoza na 48 h (Open-Meteo).
- **Odległości**: dystans, kurs i czas dojścia każdego statku do wybranego statku, portu albo wpisanej pozycji (np. `54 36.2N 018 48.0E`).
- **Bez sygnału**: ostrzeżenie u góry, gdy statek nie nadaje dłużej niż `SILENT_HOURS` (domyślnie 6 h, można zmienić w sekretach).

## Jak działa podział

1. Pozycja w strefie z `ports.csv` → **W porcie** (z nazwą portu).
2. Status AIS „zacumowany” → **W porcie**; „na kotwicy” → **Na kotwicy**.
3. Wszystko inne → **W morzu**.
4. Jeśli statek ma status „zacumowany/na kotwicy”, a płynie szybciej niż 2 kn, trafia do **W morzu** z uwagą „status AIS nieaktualny?”.

## Zmiany

- Nowy statek: dopisz wiersz w `ships.csv` na GitHubie (ikona ołówka). Aplikacja przeładuje się sama.
- Nowy port: dopisz wiersz w `ports.csv`.
- Aplikacja na Streamlit Cloud usypia się po dłuższym braku odwiedzin. Wtedy kliknij przycisk wybudzenia i poczekaj kilkadziesiąt sekund.
