"""Check the running website without calling the supplier API."""

from urllib.request import urlopen


def main():
    with urlopen('http://127.0.0.1:8000/', timeout=5) as response:
        if response.status != 200:
            raise SystemExit(1)
        response.read(1)


if __name__ == '__main__':
    main()
