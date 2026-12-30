# flight-paths

Recent flight paths over India for the Sun & Sky app. Data: adsb.lol, under the Open Database Licence (ODbL) 1.0.

Each night (set for 05:05 IST; GitHub often starts it later) a GitHub Actions job (`.github/workflows/flight-paths.yml`) runs `harvest.py`:

1. Finds Indian-registered aircraft (ICAO addresses 800000–83FFFF) in adsb.lol's public API, and
   Gulf airlines' aircraft over India. Three daytime runs do only this step.
2. Downloads each aircraft's recent track, within adsb.lol's daily request limit.
3. Splits each track into flights. Finds the airports at both ends (from `airports.tsv`). Estimates the take-off
   and landing times. Drops anything that doesn't look like a real flight.
4. Writes one file per departure airport and keeps the last 7 days.
5. Checks itself. A red run means that nothing was published (the last files could not be read, or adsb.lol gave
   no flights), or that flights fell by a third; in that case what was found is still published.

The results live on the `data` branch, which is replaced by a single new commit each night:

- `dep/<IATA>.json`: flights from that airport. Each flight has its callsign, destination, date, estimated
  take-off time (UTC), flight minutes, cruise level and about one position a minute.
- `fleet.json`: the aircraft list the job keeps between nights.
- `status.json`: the counts of the last 30 nights.
- `LICENSE`: the data licence.

The app downloads only the file for the user's departure airport and picks the flight on the phone. Nothing
about the user is sent here.

## Credits and licences

- Flight data: [adsb.lol](https://adsb.lol), ODbL 1.0. The files on the `data` branch are a derived database
  under the same licence.
- Airport positions: [OurAirports](https://ourairports.com) (public domain) and mwgg/Airports (MIT).

All times and paths are estimates, not for navigation.

## Optional key

adsb.lol allows 500 requests a day without a key. A free key from https://www.adsb.lol/request allows 1,000,
of our own: without it the limit belongs to the runner's internet address, which others may have used up.
To use one, save it as the repository secret `ADSBLOL_KEY`.
