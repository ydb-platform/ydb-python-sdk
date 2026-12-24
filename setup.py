from pathlib import Path

import setuptools

with Path("README.md").open() as r:
    long_description = r.read()

with Path("requirements.txt").open() as r:
    requirements = []
    for raw_line in r:
        line = raw_line.strip()
        if line != "":
            requirements.append(line)

setuptools.setup(
    name="ydb",
    version="3.40.1",  # AUTOVERSION
    description="YDB Python SDK",
    author="Yandex LLC",
    author_email="ydb@yandex-team.ru",
    url="http://github.com/ydb-platform/ydb-python-sdk",
    license="Apache 2.0",
    package_dir={"": "."},
    long_description=long_description,
    long_description_content_type="text/markdown",
    packages=setuptools.find_packages("."),
    package_data={"ydb": ["py.typed"]},
    classifiers=[
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Programming Language :: Python :: 3.14",
        "Programming Language :: Python :: 3 :: Only",
        "Typing :: Typed",
    ],
    python_requires=">=3.10",
    install_requires=requirements,  # requirements.txt
    extras_require={
        "yc": ["yandexcloud" ],
        "opentelemetry": ["opentelemetry-api>=1.12.0"],
    }
)
