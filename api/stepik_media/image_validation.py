"""Worker-only Stepik transport and image validation. Call through downloader."""
import hashlib
import http.client
import ipaddress
import io
import re
import socket
import ssl
import struct
from urllib.parse import urlsplit
import warnings

HOST = 'ucarecdn.stepik.net'
MAX_BYTES = 5 * 1024**2
MAX_PIXELS = 8_000_000
MAX_DIMENSION = 8192


class Failure(Exception):
    def __init__(self, category):
        self.category = category
        self.downloaded_bytes = None
        super().__init__(category)


def normalized_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 8192 or re.search(r'[\x00-\x20\x7f\\]', value):
        raise Failure('unsafe_url')
    value = 'https:' + value if value.startswith('//') else value
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or parsed.netloc.lower() not in (HOST, HOST + ':443')
                or parsed.hostname != HOST or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None or parsed.fragment):
            raise Failure('unsafe_url')
        value.encode('ascii')
    except (ValueError, UnicodeError):
        raise Failure('unsafe_url') from None
    return value


def public_address(value):
    try:
        addr = ipaddress.ip_address(value)
        if (not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved or addr.is_unspecified):
            return False
        if addr.version == 4:
            return not any(addr in ipaddress.ip_network(prefix) for prefix in ('192.0.0.0/24', '192.88.99.0/24'))
        # Conservative native IPv6 only; exclude translation/tunnel and special ranges.
        return (addr in ipaddress.ip_network('2000::/3')
                and addr not in ipaddress.ip_network('2001::/23')
                and addr.sixtofour is None and addr.teredo is None)
    except ValueError:
        return False


class PinnedConnection(http.client.HTTPConnection):
    def connect(self):
        records = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        if not records or len(records) > 64:
            raise Failure('unsafe_dns')
        for family, kind, proto, _, address in records:
            if (family not in (socket.AF_INET, socket.AF_INET6) or not public_address(address[0])
                    or address[1] != 443 or (family == socket.AF_INET6 and address[3] != 0)):
                raise Failure('unsafe_dns')
        family, _, _, _, address = records[0]
        # No create_connection(hostname): connect only to a validated numeric IP.
        raw = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        try:
            raw.settimeout(15)
            raw.connect(address)
            if ipaddress.ip_address(raw.getpeername()[0]) != ipaddress.ip_address(address[0]):
                raise Failure('unsafe_peer')
            context = ssl.create_default_context()
            self.sock = context.wrap_socket(raw, server_hostname=HOST)
        except BaseException:
            raw.close()
            raise


def fetch(url, destination, *, byte_budget=None):
    budget = MAX_BYTES + 1 if byte_budget is None else min(byte_budget, MAX_BYTES + 1)
    parsed = urlsplit(normalized_url(url))
    target = parsed.path or '/'
    if parsed.query:
        target += '?' + parsed.query
    connection = PinnedConnection(HOST, timeout=15)
    total = 0
    try:
        # Fixed headers only. http.client ignores proxy and credential environment variables.
        connection.request('GET', target, headers={'Accept': 'image/png,image/jpeg,image/webp',
                                                   'Accept-Encoding': 'identity', 'Connection': 'close'})
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise Failure('redirect')
        if response.status != 200:
            raise Failure('http_status')
        if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise Failure('content_encoding')
        length = response.getheader('Content-Length')
        if length is not None and (not length.isascii() or not length.isdecimal()
                                   or response.getheader('Transfer-Encoding') is not None):
            raise Failure('invalid_response')
        expected = int(length) if length is not None else None
        if expected is not None and expected > min(MAX_BYTES, budget):
            raise Failure('download_size')
        with destination.open('xb') as output:
            while total < budget:
                chunk = response.read(min(65536, budget - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    raise Failure('download_size')
                output.write(chunk)
        if total == budget and expected != total:
            raise Failure('download_size')
        if not total or (expected is not None and expected != total):
            raise Failure('truncated_download')
    except Failure as exc:
        exc.downloaded_bytes = total
        raise
    except ssl.SSLError:
        raise Failure('tls') from None
    except socket.gaierror:
        raise Failure('dns') from None
    except (OSError, http.client.HTTPException, ValueError):
        raise Failure('network') from None
    finally:
        connection.close()


class LimitedOutput:
    def __init__(self, stream):
        self.stream, self.size = stream, 0

    def write(self, data):
        self.size += len(data)
        if self.size > MAX_BYTES:
            raise Failure('output_size')
        return self.stream.write(data)

    def flush(self):
        self.stream.flush()


def validate(source, destination):
    from PIL import Image, ImageFile, ImageOps, ImageCms, PngImagePlugin, UnidentifiedImageError
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    try:
        if source.stat().st_size > MAX_BYTES:
            raise Failure('download_size')
        with source.open('rb') as stream:
            header = stream.read(32)
            if header.startswith(b'\x89PNG\r\n\x1a\n'):
                # Pillow verify() does not check the final IEND checksum bytes.
                stream.seek(-12, 2)
                if stream.read() != b'\x00\x00\x00\x00IEND\xaeB`\x82':
                    raise Failure('invalid_image')
                if len(header) >= 26 and header[24] == 16 and header[25] != 0:
                    # Pillow silently reduces multichannel 16-bit PNG to 8-bit.
                    raise Failure('unsupported_color_depth')
            elif header.startswith(b'RIFF') and header[8:12] == b'WEBP':
                if int.from_bytes(header[4:8], 'little') + 8 != source.stat().st_size:
                    raise Failure('invalid_image')
                if header[12:16] == b'VP8X' and len(header) > 20 and header[20] & 2:
                    raise Failure('animated')
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(source, formats=['PNG', 'JPEG', 'WEBP']) as image:
                original_format = image.format
                if original_format not in ('PNG', 'JPEG', 'WEBP'):
                    raise Failure('invalid_image')
                if image.width * image.height > MAX_PIXELS or max(image.size) > MAX_DIMENSION:
                    raise Failure('dimensions')
                if getattr(image, 'n_frames', 1) != 1 or getattr(image, 'is_animated', False):
                    raise Failure('animated')
                if image.format == 'PNG' and 'loop' in image.info:
                    raise Failure('animated')
                image.verify()
            with Image.open(source, formats=['PNG', 'JPEG', 'WEBP']) as image:
                image.load()
                image = ImageOps.exif_transpose(image)
                color_info = PngImagePlugin.PngInfo()
                if image.mode.startswith('I;16') and ('transparency' in image.info or image.info.get('icc_profile')):
                    raise Failure('unsupported_color_depth')
                # Color profiles affect visual appearance; convert to sRGB before stripping.
                if profile := image.info.get('icc_profile'):
                    try:
                        image = ImageCms.profileToProfile(image, io.BytesIO(profile), ImageCms.createProfile('sRGB'),
                                                          outputMode='RGBA' if 'A' in image.getbands() else 'RGB')
                    except (ImageCms.PyCMSError, OSError, ValueError):
                        raise Failure('color_profile') from None
                    color_info.add(b'sRGB', b'\x00')
                elif image.mode in ('CMYK', 'YCbCr'):
                    image = image.convert('RGB')
                else:
                    # These color hints are necessary for fidelity, unlike author/text/EXIF metadata.
                    if 'srgb' in image.info:
                        color_info.add(b'sRGB', bytes([image.info['srgb']]))
                    if 'gamma' in image.info:
                        color_info.add(b'gAMA', struct.pack('>I', round(image.info['gamma'] * 100000)))
                    if 'chromaticity' in image.info:
                        color_info.add(b'cHRM', struct.pack('>8I', *(round(x * 100000) for x in image.info['chromaticity'])))
                if image.mode == 'P' or 'transparency' in image.info:
                    image = image.convert('RGBA')
                image.info.clear()
                with destination.open('xb') as output:
                    image.save(LimitedOutput(output), format='PNG', compress_level=6, pnginfo=color_info)
                width, height = image.size
                image.close()
        digest = hashlib.sha256()
        with destination.open('rb') as output:
            for chunk in iter(lambda: output.read(65536), b''):
                digest.update(chunk)
        return {'format': 'PNG', 'source_format': original_format, 'width': width, 'height': height,
                'bytes': destination.stat().st_size, 'sha256': digest.hexdigest()}
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise Failure('dimensions') from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, struct.error):
        raise Failure('invalid_image') from None
