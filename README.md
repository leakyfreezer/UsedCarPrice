# Predictig suitable prices for used cars

### Authors: 

<p>Andi Kipper & Albert Lapsanit</p>

### The goal:

<p>A lot of us are buying used cars rather than new cars or trying to sell a used car ourselves, and it can be hard to determine if a price is fair for a car.</p>
<p>This is why we wanted to make a model that can predict a fair price for a used car based on its age, mileage, power, transmition type, fuel type, brand and model</p>

### About the project:

<p>We have two datasets: an ebay used car dataset, scraped in 2016, that originally contains around 370000 used car listings from Germany that we got from Kaggle and an auto24 dataset that we scraped ourselves during the last few weeks that contains about 30000 listings from Estonia.</p>
<p>There is a folder containing the files for the auto24 data and a folder for the ebay dataset.</p>
<p>In the auto24 folder auto24_data_cleaner_for_ebay_predictor.ipynb cleans the auto24 dataset, Auto24_data_test.ipynb is familiarizing and playing around with the data and auto24_pricepredictor.ipynb tests the first models for the auto24 dataset.</p>
<p>in the ebay folder ebayDatasetCleaning.ipynb does the cleaning for the ebay dataset, ebayGraphs.ipynb draws some graphs for the ebay data and the other two notebooks fit and predict the the models.</p>
<p>In the root folder there is also a file scv_format_aligner.ipynb that reformats the ebay dataset to match with the auto24 dataset so that the models can be trained on both datasets in the same way.</p>
<p>The scraper folder contains the python file for the scraper used to gather the auto24 data and the archive folder contains earlier versions of data cleaning and tests for different regression models.</p>

### Repeating the analysis:

<p>First off, it is necessary to get familiar with the data. Both of the datasets contained a significant amount of rows that would inhibit the models performance.</p>
<p>The ebay dataset originally has a car model column but in a lot of cases the model represented in that column was meaningless for example a BMW with the model '3er' meaning a 3rd series BMW, but BMW's 3rd series only contains about 20 different models so we had to extract the models from the name column which yielded a better result.</p>
<p>We also tried many different regression models before determining that HistGradientBoostingRegressor got us the most accurate results</p>